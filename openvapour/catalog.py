"""Physical evaluation and continuation of compiled pressure models."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from enum import Enum
from fractions import Fraction
import math
import re
import sys
from types import MappingProxyType
from typing import Any
import warnings

from openvapour.antoine import _AntoineCoefficientRefusal, _antoine_log10_pressure, _read_antoine_coefficients
from openvapour.channels import (
    CHANNEL_O2,
    LEGACY_FO2_PLANE,
    REACTION_PLANE_TRANSPORT_HEADSPACE,
    CompiledReactionTerm,
    ReactionTermRole,
    ReactionThermoInputs,
    channel_log10_contribution,
    compile_o2_channel_term,
    o2_potential_from_pO2_bar,
)
from openvapour.nasa_cea import Nasa7Segment, Nasa9Segment, NasaCeaDomainError, NasaCeaPolynomial
from openvapour.physical_constants import PA_PER_BAR
from openvapour.notices import _is_continuation_only_notice
from openvapour.shomate import ShomateDomainError, ShomatePolynomial, ShomateSegment, coefficients_from_mapping


# CEA / JANAF standard-state pressure P° (Pa).
_THERMO_REFERENCE_PRESSURE_PA = PA_PER_BAR
DEFAULT_EXTRAPOLATION_POLICY = "conservative_slope_continuation"
# Runtime thermo evaluator families (VR-4b). Short aliases accepted in YAML.
_THERMO_FAMILY_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "nasa7": "nasa_cea_7",
        "nasa9": "nasa_cea_9",
        "nasa_cea_7": "nasa_cea_7",
        "nasa_cea_9": "nasa_cea_9",
        "shomate": "shomate",
    }
)
RUNTIME_THERMO_EVALUATOR_FAMILIES = frozenset(
    {"nasa_cea_7", "nasa_cea_9", "shomate"}
)


class CatalogCompileError(ValueError):
    """Typed refusal raised by catalog compilation and physical evaluation.

    Catalog compile paths raise it when schema-v2 data is malformed or
    would require inference. ``CompiledPressureEvaluator.evaluate()`` also
    raises it for inputs that path already intercepts (non-finite/non-positive
    temperature, missing or non-positive activity, and pO2 values this
    method wraps). Other vapour-rail modules may still raise their own types
    on paths the catalog does not wrap; catching only ``CatalogCompileError``
    is not a complete boundary around every helper this module calls.
    """


class PressureObservable(str, Enum):
    EQUILIBRIUM_PARTIAL_PRESSURE = "equilibrium_partial_pressure"
    PURE_COMPONENT_SATURATION_PRESSURE = "pure_component_saturation_pressure"
    TOTAL_MIXTURE_PRESSURE = "total_mixture_pressure"
    ASSOCIATION_PARTIAL_PRESSURE = "association_partial_pressure"


class ValidationStatus(str, Enum):
    PENDING = "pending_validation"
    VALIDATED = "validated"


class PressureModelAvailability(str, Enum):
    AVAILABLE = "available"
    UNAVAILABLE_PENDING_ACQUISITION = "unavailable_pending_acquisition"


@dataclass(frozen=True)
class PressureEvaluation:
    pressure_pa: float
    pressure_observable: PressureObservable
    validation_status: ValidationStatus
    out_of_range: bool = False
    status: str | None = None
    acquisition_flag: str | None = None


@dataclass(frozen=True)
class _ReferencePressureModel:
    evaluator_family: str
    coefficients: Mapping[str, Any]
    points: tuple[tuple[float, float], ...]
    # Thermo-backed pressure (VR-4b nasa7/nasa9/shomate). Optional callables
    # avoid freezing large polynomial trees into every Antoine row.
    thermo_log10_pressure: Any | None = None
    # Composite carriers (base reaction × gas-exchange) evaluate the physical
    # composite at the actual T when OOR (b-145). Non-composite families take
    # the family-keyed physical continuation in CompiledPressureEvaluator
    # (t-538): direct van 't Hoff when C=0 / thermo-in-domain, else 1/T
    # tangent from the domain edge. No species-name branches (ADR-001).
    physical_composite_ood: bool = False

    def log10_pressure(self, temperature_K: float) -> float:
        if self.evaluator_family == "antoine":
            try:
                A = float(self.coefficients["A"])
                B = float(self.coefficients["B"])
                C = float(self.coefficients["C"])
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise CatalogCompileError(
                    "Antoine reference model requires numeric A, B, and C"
                ) from exc
            if temperature_K + C <= 0.0:
                raise CatalogCompileError(
                    "Antoine reference model has non-positive denominator"
                )
            return _antoine_log10_pressure(A, B, C, temperature_K)

        if self.evaluator_family == "tabulated_equilibrium":
            return _interpolate_log_pressure(self.points, temperature_K)

        if self.evaluator_family in RUNTIME_THERMO_EVALUATOR_FAMILIES:
            if self.thermo_log10_pressure is None:
                raise CatalogCompileError(
                    f"thermo family {self.evaluator_family!r} missing compiled "
                    "pressure dispatch"
                )
            return float(self.thermo_log10_pressure(temperature_K))

        raise CatalogCompileError(
            f"unsupported reference pressure evaluator {self.evaluator_family!r}"
        )


def realize_log10_pressure_pa(log10_pressure: float) -> tuple[float, str | None]:
    """Map ``log10(P/Pa)`` onto a finite positive pressure.

    Representable powers are bit-for-bit ``10**log10_pressure``. A log
    below ``log10`` of the minimum positive float returns that minimum
    and ``numerical_underflow_floor``: activity depletion can drive a
    trace carrier under the IEEE range, and substituting 0 would be a
    silent zero (d-367). A log above ``log10`` of the largest finite
    float, and the endpoint equal to that logarithm, return that
    ceiling and ``numerical_overflow_ceiling``. ``10**`` of the endpoint
    raises ``OverflowError``: ``log10`` rounds the ceiling above every
    finite power of ten, and the strict ``>`` comparison is false for
    the logarithm of itself. That overflow is the ceiling, not an abort
    (d-367). The adjacent float toward zero is the power
    1.7976931348620926e+308 Pa with no flag. A non-finite power that is
    neither clamp is returned unchanged; the caller refuses it. Units
    remain Pa. The Langmuir surface laws call this same function. Their
    overflow disposition is a typed refusal rather than the ceiling.
    """

    minimum_positive_pa = math.nextafter(0.0, math.inf)
    maximum_finite_pa = math.nextafter(sys.float_info.max, 0.0)
    # Premise: P = 10**log10(P) Pa. Compare the log to the endpoint logs
    # so a representable power is never replaced. Sanity: log10 = -302.5
    # is 3.162277660168379e-303 Pa, above the ~5e-324 Pa minimum, and is
    # returned unchanged. log10 = -330 is the minimum, flagged.
    # log10(maximum_finite_pa) is not strictly above itself, but 10** of
    # that rounded log overflows. The adjacent log toward zero does not:
    # 10**nextafter(endpoint, 0) = 1.7976931348620926e+308 Pa.
    if log10_pressure < math.log10(minimum_positive_pa):
        return minimum_positive_pa, "numerical_underflow_floor"
    if log10_pressure > math.log10(maximum_finite_pa):
        return maximum_finite_pa, "numerical_overflow_ceiling"
    try:
        pressure = 10.0**log10_pressure
    except OverflowError:
        return maximum_finite_pa, "numerical_overflow_ceiling"
    return pressure, None


def _thermo_domain_extension_notice(
    error: Exception, evaluator_band: tuple[float, float]
) -> dict[str, Any]:
    reason = str(error)
    return {
        "reason": reason,
        "authority_level": "extrapolated",
        "certified_band": {
            "temperature_K": [float(evaluator_band[0]), float(evaluator_band[1])]
        },
        "continuation": "reciprocal_T_tangent",
    }


def _primary_temperature_notice(
    notice: Mapping[str, Any],
) -> Mapping[str, Any] | None:
    """Select a real continuation notice, excluding its method-only marker."""

    if not notice or _is_continuation_only_notice(notice):
        return None
    return dict(notice)


@dataclass(frozen=True)
class CompiledPressureEvaluator:
    """One immutable pressure path shared by evaporation and condensation.

    t-571 Phase 1: the O2 chemical-potential channel is first citizen.  Scalar
    ``pO2_exponent`` / ``pO2_reference_bar`` remain as the compatibility view
    of the compiled O2 :class:`CompiledReactionTerm`; evaluation through
    either the legacy kwargs or :class:`ReactionThermoInputs` is bit-identical
    for every existing catalog row.
    """

    species_id: str
    evaluator_family: str
    pressure_observable: PressureObservable
    species_basis: str
    valid_temperature_K: tuple[float, float]
    validation_status: ValidationStatus
    reference_model: _ReferencePressureModel
    extrapolation_policy: str
    out_of_range_status: str
    acquisition_flag: str
    activity_exponent: float = 0.0
    pO2_exponent: float = 0.0
    pO2_reference_bar: float = 1.0
    oxygen_fugacity_channel: str | None = None
    reaction_terms: tuple[CompiledReactionTerm, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "reaction_terms", tuple(self.reaction_terms))

    @property
    def o2_channel_term(self) -> CompiledReactionTerm | None:
        for term in self.reaction_terms:
            if (
                term.role is ReactionTermRole.EXCHANGE_CHANNEL
                and term.input_id == CHANNEL_O2
            ):
                return term
        return None

    @staticmethod
    def _o2_potential(**kwargs):
        return o2_potential_from_pO2_bar(**kwargs, warn=lambda notice: warnings.warn(str(notice)))

    def _floor_notice(self, pressure_pa, o2_potential, pO2_bar):
        return None

    @staticmethod
    def _source_activity(source_activity, reaction_inputs):
        return source_activity

    def evaluate(
        self,
        temperature_K: float,
        *,
        source_activity: float | None = None,
        pO2_bar: float | None = None,
        reaction_inputs: ReactionThermoInputs | None = None,
    ) -> PressureEvaluation:
        temperature_K = _finite_positive(temperature_K, "temperature_K")
        low, high = self.valid_temperature_K
        out_of_range = temperature_K < low or temperature_K > high

        temperature_notice: dict[str, Any] = {}
        if out_of_range:
            if self.extrapolation_policy != DEFAULT_EXTRAPOLATION_POLICY:
                raise CatalogCompileError(
                    f"{self.species_id}: unsupported extrapolation policy "
                    f"{self.extrapolation_policy!r}"
                )
            # Anti-cliff: continuous non-zero at the domain edge (no silent
            # zero). Consumers may compute with this continuation but must
            # preserve its extrapolated, non-certifying status. Continuation
            # value is physical (family-keyed van 't Hoff / 1/T tangent /
            # composite thermo) — never attenuated linear-T slope invention
            # (b-145 composites; t-538 all non-composite families).
            log10_reference = self._out_of_domain_log10_continuation(
                temperature_K, temperature_notice=temperature_notice,
            )
            primary_temperature_notice = _primary_temperature_notice(
                temperature_notice
            )
        else:
            log10_reference = self.reference_model.log10_pressure(temperature_K)
            primary_temperature_notice = None

        log10_pressure = log10_reference
        if self.activity_exponent:
            activity_value = self._source_activity(source_activity, reaction_inputs)
            if activity_value is None:
                raise CatalogCompileError(
                    f"{self.species_id}: activity-dependent evaluator requires "
                    "explicit source_activity; implicit a=1 is forbidden"
                )
            activity = _finite_positive(activity_value, "source_activity")
            log10_pressure += self.activity_exponent * math.log10(activity)

        # O2 / exchange-channel terms (t-571). Within the stated evaluator band,
        # bit-identical with the pre-t-571 scalar path for every row. Both the
        # legacy pO2_bar kwargs and the typed ReactionThermoInputs path reduce
        # to e · log10(p / p_ref) via channel_log10_contribution +
        # the legacy_scalar_adapter.
        o2_term = self.o2_channel_term
        needs_o2 = abs(self.pO2_exponent) > 0.0 or o2_term is not None
        o2_potential = None
        pO2_bar_raw = pO2_bar
        if needs_o2:
            plane = (
                LEGACY_FO2_PLANE.get(self.oxygen_fugacity_channel or "")
                or REACTION_PLANE_TRANSPORT_HEADSPACE
            )
            o2_potential = None
            if reaction_inputs is not None and CHANNEL_O2 in reaction_inputs.channels:
                o2_potential = reaction_inputs.channels[CHANNEL_O2]
            elif pO2_bar is not None:
                try:
                    o2_potential = self._o2_potential(
                        pO2_bar=pO2_bar,
                        temperature_K=temperature_K,
                        reaction_plane=plane,
                        pO2_reference_bar=self.pO2_reference_bar,
                    )
                except (TypeError, ValueError) as exc:
                    if isinstance(exc, CatalogCompileError):
                        raise
                    raise CatalogCompileError(
                        f"{self.species_id}: {exc}"
                    ) from exc
            else:
                raise CatalogCompileError(
                    f"{self.species_id}: oxygen-dependent evaluator requires "
                    f"explicit {self.oxygen_fugacity_channel or 'pO2'} input"
                )

            term = o2_term
            if term is None:
                # Invert e = -nu_O2 / nu_g with nu_g = 1 → nu_O2 = -e.
                term = compile_o2_channel_term(
                    signed_nu_o2=-float(self.pO2_exponent),
                    target_nu=1.0,
                    reaction_plane=plane,
                    pO2_reference_bar=self.pO2_reference_bar,
                )
            try:
                log10_pressure += channel_log10_contribution(
                    term,
                    o2_potential,
                    legacy_pO2_reference_bar=self.pO2_reference_bar,
                )
            except ValueError as exc:
                raise CatalogCompileError(
                    f"{self.species_id}: O2 channel evaluation failed: {exc}"
                ) from exc

            for extra in self.reaction_terms:
                if extra.role is not ReactionTermRole.EXCHANGE_CHANNEL:
                    continue
                if extra.input_id == CHANNEL_O2:
                    continue
                if (
                    reaction_inputs is None
                    or extra.input_id not in reaction_inputs.channels
                ):
                    raise CatalogCompileError(
                        f"{self.species_id}: missing channel input "
                        f"{extra.input_id} (Phase 1: only O2 is owned)"
                    )
                pot = reaction_inputs.channels[extra.input_id]
                try:
                    log10_pressure += channel_log10_contribution(extra, pot)
                except ValueError as exc:
                    raise CatalogCompileError(
                        f"{self.species_id}: channel {extra.input_id} "
                        f"evaluation failed: {exc}"
                    ) from exc

        # Endpoint policy lives in realize_log10_pressure_pa. Out-of-range
        # thermo status still wins over the numerical continuation flag.
        pressure_pa, numerical_status = realize_log10_pressure_pa(log10_pressure)
        numerical_underflow = numerical_status == "numerical_underflow_floor"
        numerical_overflow = numerical_status == "numerical_overflow_ceiling"
        if not math.isfinite(pressure_pa) or pressure_pa <= 0.0:
            raise CatalogCompileError(
                f"{self.species_id}: evaluator produced invalid pressure"
            )
        evaluation = PressureEvaluation(
            pressure_pa=pressure_pa,
            pressure_observable=self.pressure_observable,
            validation_status=self.validation_status,
            out_of_range=out_of_range,
            status=(
                self.out_of_range_status
                if out_of_range
                else "numerical_underflow_floor"
                if numerical_underflow
                else "numerical_overflow_ceiling"
                if numerical_overflow
                else None
            ),
            acquisition_flag=(
                self.acquisition_flag
                if out_of_range
                else (
                    f"pressure_below_float_range:{self.species_id}"
                    if numerical_underflow
                    else f"pressure_above_float_range:{self.species_id}"
                    if numerical_overflow
                    else None
                )
            ),
        )
        # Non-field attributes so t-622 dataclass canonicalization is unchanged.
        # Keep green's primary notice order and publish collected disclosures
        # through the shared owner below.
        from openvapour.notices import (
            explicit_singular_notice,
            merge_public_notice,
            notice_attribute,
            public_carrier_notices,
        )

        # Keep the endpoint decision even when temperature status takes
        # precedence. Non-field attributes preserve t-622 canonicalization.
        if numerical_status is not None:
            object.__setattr__(evaluation, "numerical_status", numerical_status)
        receipt = (
            o2_potential.observation_or_setpoint_receipt
            if o2_potential is not None
            else None
        )
        receipt_notices = (
            public_carrier_notices(receipt)
            if isinstance(receipt, Mapping)
            else {}
        )
        o2_notice = explicit_singular_notice(
            receipt,
            "extrapolation_notice",
        )
        floor_notice = None
        if not o2_notice and not primary_temperature_notice:
            floor_notice = self._floor_notice(pressure_pa, o2_potential, pO2_bar_raw)
        primary_notice = (
            o2_notice or primary_temperature_notice or floor_notice
        )

        # Per zzj-R3, publish the plural only when it differs from the
        # singular primary; receipt shape does not gate the collected notices.
        extrapolation_items: list[Mapping[str, Any]] = []
        if primary_notice:
            extrapolation_items.append(primary_notice)
        if (
            primary_temperature_notice
            and primary_temperature_notice != primary_notice
        ):
            extrapolation_items.append(primary_temperature_notice)
        extrapolation_items.extend(
            receipt_notices.get("extrapolation_notice") or ()
        )
        self_notices = public_carrier_notices(self)
        extrapolation_items.extend(
            self_notices.get("extrapolation_notice") or ()
        )
        if floor_notice:
            extrapolation_items.append(floor_notice)
        distinct_extrapolation = notice_attribute(extrapolation_items)
        if isinstance(distinct_extrapolation, Mapping):
            extrapolation_items = [dict(distinct_extrapolation)]
        elif isinstance(distinct_extrapolation, list):
            extrapolation_items = distinct_extrapolation
        else:
            extrapolation_items = []
        extrapolation_publication: dict[str, Any] = {}
        if isinstance(primary_notice, Mapping):
            merge_public_notice(
                extrapolation_publication,
                "extrapolation_notice",
                primary_notice,
            )
        for notice in extrapolation_items:
            merge_public_notice(
                extrapolation_publication,
                "extrapolation_notices",
                notice,
            )
        object.__setattr__(
            evaluation,
            "extrapolation_notice",
            extrapolation_publication.get("extrapolation_notice"),
        )
        if "extrapolation_notices" in extrapolation_publication:
            object.__setattr__(
                evaluation,
                "extrapolation_notices",
                extrapolation_publication["extrapolation_notices"],
            )
        # Receipt notices and evaluator notices share a key. Assigning the
        # evaluator last used to drop a distinct notice on the oxygen receipt.
        # Merge every other notice key from both carriers as well.
        merged_notices: dict[str, list[Mapping[str, Any]]] = {}
        for notice_source in (receipt_notices, self_notices):
            for notice_key, items in notice_source.items():
                if notice_key == "extrapolation_notice":
                    continue
                merged_notices.setdefault(notice_key, []).extend(items)
        for notice_key, items in merged_notices.items():
            object.__setattr__(evaluation, notice_key, notice_attribute(items))
        return evaluation

    def _out_of_domain_log10_continuation(
        self, temperature_K: float, *, temperature_notice: dict[str, Any] | None = None,
    ) -> float:
        """Continuous out-of-domain estimate (anti-cliff; not claim authority).

        Owner-ratified anti-cliff policy: never drop to silent zero at the
        fit-domain edge (that would invent a volatility cliff). The returned
        number is the best available *physical* continuation, not certifying
        evidence. Status remains OOR/status-bearing regardless of branch.

        Family-keyed physical mechanism (ADR-001 — no species-name branches;
        b-145 composites + t-538 non-composites):

        1. **Physical composite** (``physical_composite_ood``): evaluate the
           compiled composite at the requested T. Constituent polynomial
           families and domains are row-specific (not a single CEA window).

        2. **Direct van 't Hoff** (Antoine / standard_reaction_term ref with
           C = 0; pure thermo families while polys are in-domain): the
           reference model *is* Clausius–Clapeyron linear-in-1/T (or the
           thermo surface itself). Evaluate at the actual T — no invented
           slope change.

        3. **1/T continuation from the domain edge** (Antoine C ≠ 0 uses the
           analytic tangent of A−B/(T+C); tabulated_equilibrium uses a 1/T
           chord through the two edge cells; thermo when polys themselves
           are OOR uses a finite-difference 1/T slope). Replaces the prior
           attenuated linear-T slope that invented multi-dex low-T pressure.
        """
        if self.reference_model.physical_composite_ood:
            # Compose the landed exchange and base-pressure models while their
            # constituents accept T. Both scalar and typed consumers share the
            # fallback and its original constituent-domain reason here.
            try:
                return float(self.reference_model.log10_pressure(temperature_K))
            except (NasaCeaDomainError, ShomateDomainError) as exc:
                if temperature_notice is not None:
                    temperature_notice.update(
                        _thermo_domain_extension_notice(
                            exc, self.valid_temperature_K
                        )
                    )
                return self._reciprocal_T_tangent_log10(temperature_K)

        mode = self._physical_oor_continuation_mode()
        if mode == "direct":
            return float(self.reference_model.log10_pressure(temperature_K))

        if mode == "direct_with_tangent_fallback":
            # Pure thermo rows (nasa_cea_*/shomate, non-composite): the
            # polynomial surface is the physical pressure. Prefer it when the
            # polys themselves accept T; fall back to 1/T tangent when the
            # thermo domain is also exceeded (e.g. CEA P-family floor 699 K).
            try:
                return float(self.reference_model.log10_pressure(temperature_K))
            except (NasaCeaDomainError, ShomateDomainError, CatalogCompileError) as exc:
                if temperature_notice is not None and isinstance(
                    exc, (NasaCeaDomainError, ShomateDomainError)
                ):
                    temperature_notice.update(
                        _thermo_domain_extension_notice(
                            exc, self.valid_temperature_K
                        )
                    )
                return self._reciprocal_T_tangent_log10(temperature_K)

        # mode == "reciprocal_T_tangent"
        if temperature_notice is not None:
            temperature_notice["continuation"] = "reciprocal_T_tangent"
        return self._reciprocal_T_tangent_log10(temperature_K)

    def _physical_oor_continuation_mode(self) -> str:
        """Pick the physical OOR mode from evaluator / reference family only.

        Returns one of ``\"direct\"``, ``\"direct_with_tangent_fallback\"``,
        ``\"reciprocal_T_tangent\"``. Keyed by family structure (ADR-001) —
        never by species id.
        """
        fam = self.evaluator_family
        ref = self.reference_model

        if fam in RUNTIME_THERMO_EVALUATOR_FAMILIES:
            return "direct_with_tangent_fallback"

        # Antoine pressure rows, and standard_reaction_term rows whose
        # reference_pressure_model is Antoine: C=0 is exact van 't Hoff
        # (Ellingham ΔG linear-in-T ⇒ log10 P = A − B/T). C ≠ 0 is an
        # empirical in-domain fit — continue with the 1/T tangent of that
        # fit rather than evaluating the C-curved form outside its window.
        if ref.evaluator_family == "antoine":
            try:
                C = float(ref.coefficients["C"])
            except (KeyError, TypeError, ValueError) as exc:
                raise CatalogCompileError(
                    f"{self.species_id}: Antoine OOR continuation requires "
                    "numeric C"
                ) from exc
            if abs(C) <= 1.0e-12:
                return "direct"
            return "reciprocal_T_tangent"

        if (
            fam == "tabulated_equilibrium"
            or ref.evaluator_family == "tabulated_equilibrium"
        ):
            return "reciprocal_T_tangent"

        # Unknown / future families: still physical 1/T, never attenuated
        # linear-T slope invention.
        return "reciprocal_T_tangent"

    def _reciprocal_T_tangent_log10(self, temperature_K: float) -> float:
        """Continue log10 P as linear in 1/T from the supported domain edge.

        Premise (Clausius–Clapeyron / van 't Hoff): near a local temperature
        where reaction ΔH is slowly varying,
            d(ln P) / d(1/T) = −ΔH/R ≈ const,
        so log10 P is locally linear in 1/T. Algebra: let L(T)=log10 P(T),
        Tb the nearer domain edge, and
            s = dL/d(1/T)|_Tb = (dL/dT)|_Tb · (−Tb²).
        Then
            L(T) = L(Tb) + s · (1/T − 1/Tb).
        For Antoine A−B/(T+C) the analytic derivative of that form is used:
            dL/dT = B/(T+C)² ⇒ s = −B · Tb² / (Tb+C)².
        For tabulated_equilibrium the two edge cells are refit as a chord
        linear in 1/T (constant-ΔH through those two points). That chord is
        not the tangent of the in-domain interpolant: in-domain
        ``_interpolate_log_pressure`` is linear in T, so the value is
        continuous at Tb while dL/dT generally is not. Derivation of the
        high-boundary slope ratio: in-domain
            dL/dT = (L1−L0)/(T1−T0);
        OOR chord
            L(T)=L0+(L1−L0)·(1/T−1/T0)/(1/T1−1/T0)
        has
            dL/dT|_T1 = (L1−L0)·(T0/T1)/(T1−T0),
        so (dL/dT)_OOR / (dL/dT)_in = T0/T1. At a low boundary the ratio is
        T1/T0. Units: L is log10(Pa); s has units log10(Pa)·K; 1/T is K⁻¹;
        T0/T1 is dimensionless. Sanity: T0=1000 K, T1=2000 K → ratio 1/2;
        at T=Tb, L matches the in-domain edge (no cliff); for pure van 't
        Hoff (C=0) L=A−B/T the Antoine tangent *is* that function.
        """
        low, high = self.valid_temperature_K
        boundary = low if temperature_K < low else high
        if not (math.isfinite(temperature_K) and temperature_K > 0.0):
            raise CatalogCompileError(
                f"{self.species_id}: OOR 1/T continuation requires T > 0 K"
            )
        if not (math.isfinite(boundary) and boundary > 0.0):
            raise CatalogCompileError(
                f"{self.species_id}: OOR 1/T continuation requires boundary > 0 K"
            )

        ref = self.reference_model

        if ref.physical_composite_ood:
            # The fit edge is inside every constituent's contiguous cover
            # (checked at compile time). Bracket the actual support edge
            # between that accepted T and the rejected request. Stop at
            # adjacent floats so the join is the last supported temperature,
            # not an arbitrary tolerance or the unrelated catalog fit edge.
            rejected = temperature_K
            while True:
                probe = boundary + (rejected - boundary) * 0.5
                if probe == boundary or probe == rejected:
                    break
                try:
                    ref.log10_pressure(probe)
                except (NasaCeaDomainError, ShomateDomainError):
                    rejected = probe
                else:
                    boundary = probe

        if ref.evaluator_family == "antoine":
            try:
                A = float(ref.coefficients["A"])
                B = float(ref.coefficients["B"])
                C = float(ref.coefficients["C"])
            except (KeyError, TypeError, ValueError) as exc:
                raise CatalogCompileError(
                    f"{self.species_id}: Antoine 1/T continuation requires "
                    "numeric A, B, C"
                ) from exc
            denom = boundary + C
            if denom <= 0.0:
                raise CatalogCompileError(
                    f"{self.species_id}: Antoine 1/T continuation has "
                    "non-positive denominator at boundary"
                )
            boundary_log = _antoine_log10_pressure(A, B, C, boundary)
            # s = dL/d(1/T) = −B · Tb² / (Tb+C)²
            s = -B * (boundary * boundary) / (denom * denom)
            return boundary_log + s * (1.0 / temperature_K - 1.0 / boundary)

        if ref.evaluator_family == "tabulated_equilibrium":
            points = ref.points
            if len(points) < 2:
                raise CatalogCompileError(
                    f"{self.species_id}: tabulated 1/T continuation needs "
                    "≥2 points"
                )
            if temperature_K < low:
                left, right = points[0], points[1]
            else:
                left, right = points[-2], points[-1]
            t0, p0 = float(left[0]), float(left[1])
            t1, p1 = float(right[0]), float(right[1])
            if min(t0, t1, p0, p1) <= 0.0:
                raise CatalogCompileError(
                    f"{self.species_id}: tabulated edge cells must be positive"
                )
            inv0 = 1.0 / t0
            inv1 = 1.0 / t1
            d_inv = inv1 - inv0
            if d_inv == 0.0:
                raise CatalogCompileError(
                    f"{self.species_id}: tabulated edge cells share 1/T"
                )
            log0 = math.log10(p0)
            log1 = math.log10(p1)
            # Linear-in-1/T through the two edge cells; evaluate at T.
            # This is a 1/T chord, not the tangent of the in-domain linear-T
            # interpolant (see _reciprocal_T_tangent_log10).
            return log0 + (log1 - log0) * ((1.0 / temperature_K) - inv0) / d_inv

        # General / thermo fallback: finite-difference dL/dT just inside the
        # domain, convert to dL/d(1/T), continue. Prefer analytic when the
        # reference surface is smooth.
        span = max(high - low, 1.0)
        step = min(max(span * 1.0e-4, 1.0e-3), 1.0)
        inside = boundary + step if temperature_K < low else boundary - step
        if inside <= 0.0:
            inside = boundary + step  # force positive probe
        boundary_log = float(ref.log10_pressure(boundary))
        inside_log = float(ref.log10_pressure(inside))
        dL_dT = (boundary_log - inside_log) / (boundary - inside)
        # s = dL/d(1/T) = dL/dT · dT/d(1/T) = dL/dT · (−T²)
        s = dL_dT * (-(boundary * boundary))
        return boundary_log + s * (1.0 / temperature_K - 1.0 / boundary)

    # Compat alias — older tests/callers may still import the private name.
    _conservative_log10_continuation = _out_of_domain_log10_continuation


def _interpolate_log_pressure(
    points: tuple[tuple[float, float], ...], temperature_K: float
) -> float:
    if temperature_K <= points[0][0]:
        left, right = points[0], points[1]
    elif temperature_K >= points[-1][0]:
        left, right = points[-2], points[-1]
    else:
        for left, right in zip(points, points[1:]):
            if left[0] <= temperature_K <= right[0]:
                break
    fraction = (temperature_K - left[0]) / (right[0] - left[0])
    return math.log10(left[1]) + fraction * (
        math.log10(right[1]) - math.log10(left[1])
    )


def _evaluation_pO2_bar_used(
    *,
    o2_potential: Any | None,
    validate: Callable[[float], float],
    pO2_bar: float | None,
) -> float | None:
    if o2_potential is not None:
        used = getattr(o2_potential, "legacy_pO2_bar", None)
        if used is not None:
            try:
                value = float(used)
            except (TypeError, ValueError):
                value = None
            else:
                if math.isfinite(value) and value > 0.0:
                    return value
    if pO2_bar is None:
        return None
    try:
        raw = float(pO2_bar)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(raw) or raw <= 0.0:
        return None
    return validate(raw)


def _finite_positive(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        raise CatalogCompileError(f"{field_name} must be numeric, not boolean")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise CatalogCompileError(f"{field_name} must be numeric") from exc
    if not math.isfinite(result) or result <= 0.0:
        raise CatalogCompileError(f"{field_name} must be finite and positive")
    return result


def _mapping(value: Any, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise CatalogCompileError(f"{field_name} must be a mapping")
    return value


def _required_string(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CatalogCompileError(f"{field_name} must be a non-empty string")
    return value.strip()


def _finite_real(value: Any, field_name: str) -> float:
    """Coerce a finite real, including zero and negatives; refuse bool/NaN/inf."""

    if isinstance(value, bool):
        raise CatalogCompileError(f"{field_name} must be numeric, not boolean")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise CatalogCompileError(f"{field_name} must be numeric") from exc
    if not math.isfinite(result):
        raise CatalogCompileError(f"{field_name} must be finite")
    return result


_PHASE_SUFFIX = re.compile(r"\([^)]*\)$")


def _strip_phase_suffix(formula: str) -> str:
    """``M(g)`` / ``O2(cr)`` → ``M`` / ``O2``; bare formulas unchanged."""
    return _PHASE_SUFFIX.sub("", str(formula).strip())


def _source_reaction_components(
    reaction: object,
) -> tuple[tuple[int, str, Fraction], ...] | None:
    if not isinstance(reaction, Mapping):
        return None
    components: list[tuple[int, str, Fraction]] = []
    for sign, side in ((-1, "reactants"), (1, "products")):
        members = reaction.get(side)
        if members is None:
            members = []
        if not isinstance(members, list):
            return None
        for member in members:
            if not isinstance(member, Mapping):
                return None
            formula = member.get("formula")
            try:
                amount = Fraction(str(member.get("stoichiometry")))
            except (TypeError, ValueError, ZeroDivisionError):
                return None
            if not formula or amount <= 0:
                return None
            components.append((sign, str(formula), amount))
    return tuple(components) or None


def source_reaction_terms(reaction: object) -> dict[str, Fraction] | None:
    """Return the signed bare-formula map for one declared source reaction."""

    components = _source_reaction_components(reaction)
    if components is None:
        return None
    signed: dict[str, Fraction] = {}
    for sign, formula, amount in components:
        key = _strip_phase_suffix(formula)
        signed[key] = signed.get(key, Fraction(0)) + sign * amount
    return {key: value for key, value in signed.items() if value != 0} or None


def _domain_temperature_bounds(
    domain: Mapping[str, Any], *, field: str
) -> tuple[float, float]:
    """Read ``temperature_K: [lo, hi]`` or CEA-ingest ``T_min_K``/``T_max_K``."""
    bounds = domain.get("temperature_K")
    if (
        isinstance(bounds, Sequence)
        and not isinstance(bounds, (str, bytes))
        and len(bounds) == 2
    ):
        low = _finite_positive(bounds[0], f"{field}.temperature_K[0]")
        high = _finite_positive(bounds[1], f"{field}.temperature_K[1]")
    elif "T_min_K" in domain and "T_max_K" in domain:
        low = _finite_positive(domain.get("T_min_K"), f"{field}.T_min_K")
        high = _finite_positive(domain.get("T_max_K"), f"{field}.T_max_K")
    else:
        raise CatalogCompileError(
            f"{field} must provide temperature_K [low, high] or T_min_K/T_max_K"
        )
    if low >= high:
        raise CatalogCompileError(f"{field}: invalid temperature domain")
    return low, high


def _require_poly_covers_domain(
    *,
    species_id: str,
    label: str,
    poly: Any,
    domain_low: float,
    domain_high: float,
) -> None:
    """Compile-time: model domain must sit inside every polynomial segment cover."""
    t_min = float(getattr(poly, "T_min_K"))
    t_max = float(getattr(poly, "T_max_K"))
    if t_min > domain_low + 1.0e-12 or t_max < domain_high - 1.0e-12:
        raise CatalogCompileError(
            f"{species_id}: thermo polynomial {label!r} covers "
            f"[{t_min}, {t_max}] K but model valid_domain is "
            f"[{domain_low}, {domain_high}] K — polynomial must cover the "
            "full declared model domain"
        )


def _normalize_thermo_family(raw: str, *, field: str) -> str:
    key = raw.strip()
    # Accept ``evaluator: nasa9`` spelling as an alias of evaluator_family.
    if key not in _THERMO_FAMILY_ALIASES and key.lower() in _THERMO_FAMILY_ALIASES:
        key = key.lower()
    if key not in _THERMO_FAMILY_ALIASES:
        raise CatalogCompileError(
            f"{field}: unknown thermo evaluator family {raw!r}; "
            f"expected one of {sorted(set(_THERMO_FAMILY_ALIASES))}"
        )
    return _THERMO_FAMILY_ALIASES[key]


def _compile_reference_model(
    species_id: str, model: Mapping[str, Any]
) -> _ReferencePressureModel:
    family = _required_string(
        model.get("evaluator_family"), f"{species_id}.reference.evaluator_family"
    )
    coefficients: Mapping[str, Any] = {}
    points: tuple[tuple[float, float], ...] = ()
    if family == "antoine":
        coefficients = _mapping(
            model.get("coefficients"), f"{species_id}.reference.coefficients"
        )
        try:
            _read_antoine_coefficients(coefficients)
        except _AntoineCoefficientRefusal as exc:
            raise CatalogCompileError(
                f"{species_id}.reference.coefficients: {exc}"
            ) from exc
    elif family == "tabulated_equilibrium":
        raw_points = model.get("points")
        if not isinstance(raw_points, list) or len(raw_points) < 2:
            raise CatalogCompileError(
                f"{species_id}: tabulated reference requires at least two points"
            )
        parsed: list[tuple[float, float]] = []
        for index, value in enumerate(raw_points):
            point = _mapping(value, f"{species_id}.points[{index}]")
            parsed.append(
                (
                    _finite_positive(point.get("temperature_K"), "temperature_K"),
                    _finite_positive(point.get("pressure_Pa"), "pressure_Pa"),
                )
            )
        points = tuple(sorted(parsed))
        if len({item[0] for item in points}) != len(points):
            raise CatalogCompileError(f"{species_id}: duplicate table temperature")
    else:
        raise CatalogCompileError(
            f"{species_id}: unsupported reference evaluator {family!r}"
        )
    return _ReferencePressureModel(
        evaluator_family=family,
        coefficients=MappingProxyType(deepcopy(dict(coefficients))),
        points=points,
    )


def _polynomial_from_thermo_record(
    *,
    name: str,
    family: str,
    record: Mapping[str, Any],
    default_standard_state: str | None = None,
) -> NasaCeaPolynomial | ShomatePolynomial:
    """Build a landed NASA or Shomate polynomial from a catalog thermo record."""
    fam = family
    if record.get("evaluator_family") or record.get("evaluator"):
        fam = _normalize_thermo_family(
            str(record.get("evaluator_family") or record.get("evaluator")),
            field=f"{name}.evaluator",
        )
    standard_state = (
        record.get("standard_state")
        or default_standard_state
    )
    if not isinstance(standard_state, str) or not standard_state.strip():
        raise CatalogCompileError(
            f"{name}: thermo record requires standard_state convention"
        )
    standard_state = standard_state.strip()
    delta_f = record.get("delta_f_H_298_15_J_per_mol")
    delta_f_f = float(delta_f) if delta_f is not None else None
    formula = record.get("formula")
    formula_s = str(formula) if formula is not None else None
    citation = record.get("citation")
    citation_s = str(citation) if citation is not None else None
    Pstd = _finite_positive(
        record.get("reference_pressure_Pa", _THERMO_REFERENCE_PRESSURE_PA),
        f"{name}.reference_pressure_Pa",
    )

    if fam in ("nasa_cea_7", "nasa_cea_9"):
        segments_raw = record.get("segments")
        if not isinstance(segments_raw, list) or not segments_raw:
            raise CatalogCompileError(
                f"{name}: NASA thermo record requires a non-empty segments list"
            )
        segs: list[Any] = []
        for index, seg in enumerate(segments_raw):
            sm = _mapping(seg, f"{name}.segments[{index}]")
            t_min = float(sm.get("T_min_K", sm.get("t_min_K")))
            t_max = float(sm.get("T_max_K", sm.get("t_max_K")))
            if fam == "nasa_cea_7":
                coeffs = sm.get("coefficients") or sm.get("a_coefficients")
                if not isinstance(coeffs, (list, tuple)) or len(coeffs) != 7:
                    raise CatalogCompileError(
                        f"{name}: NASA-7 segment needs 7 coefficients"
                    )
                segs.append(
                    Nasa7Segment(
                        t_min,
                        t_max,
                        tuple(float(c) for c in coeffs),  # type: ignore[arg-type]
                    )
                )
            else:
                coeffs = sm.get("a_coefficients") or sm.get("coefficients")
                if not isinstance(coeffs, (list, tuple)) or len(coeffs) != 7:
                    raise CatalogCompileError(
                        f"{name}: NASA-9 segment needs 7 a-coefficients"
                    )
                try:
                    b1 = float(sm["b1"])
                    b2 = float(sm["b2"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise CatalogCompileError(
                        f"{name}: NASA-9 segment requires b1 and b2"
                    ) from exc
                segs.append(
                    Nasa9Segment(
                        t_min,
                        t_max,
                        tuple(float(c) for c in coeffs),  # type: ignore[arg-type]
                        b1,
                        b2,
                    )
                )
        return NasaCeaPolynomial(
            name=name,
            family=fam,  # type: ignore[arg-type]
            standard_state=standard_state,  # type: ignore[arg-type]
            segments=tuple(segs),
            formula=formula_s,
            delta_f_H_298_15_J_per_mol=delta_f_f,
            citation=citation_s,
            reference_pressure_Pa=Pstd,
        )

    if fam == "shomate":
        segments_raw = record.get("segments")
        segs_s: list[ShomateSegment] = []
        if isinstance(segments_raw, list) and segments_raw:
            for index, seg in enumerate(segments_raw):
                sm = _mapping(seg, f"{name}.segments[{index}]")
                t_min = float(sm.get("T_min_K", sm.get("range_K", [None, None])[0]))
                t_max = float(sm.get("T_max_K", sm.get("range_K", [None, None])[1]))
                coeffs_raw = sm.get("coefficients") or sm.get("coeffs")
                coeffs = coefficients_from_mapping(coeffs_raw)
                segs_s.append(
                    ShomateSegment(t_min, t_max, coeffs)  # type: ignore[arg-type]
                )
        else:
            # Single-segment form: coefficients + valid domain on the record.
            domain = record.get("valid_domain") or record.get("range_K")
            if isinstance(domain, Mapping) and "temperature_K" in domain:
                bounds = domain["temperature_K"]
                t_min, t_max = float(bounds[0]), float(bounds[1])
            elif isinstance(domain, (list, tuple)) and len(domain) == 2:
                t_min, t_max = float(domain[0]), float(domain[1])
            else:
                raise CatalogCompileError(
                    f"{name}: Shomate record needs segments or valid temperature bounds"
                )
            coeffs_raw = record.get("coefficients") or record.get("coeffs")
            coeffs = coefficients_from_mapping(coeffs_raw)
            segs_s.append(
                ShomateSegment(t_min, t_max, coeffs)  # type: ignore[arg-type]
            )
        return ShomatePolynomial(
            name=name,
            standard_state=standard_state,  # type: ignore[arg-type]
            segments=tuple(segs_s),
            formula=formula_s,
            delta_f_H_298_15_J_per_mol=delta_f_f,
            citation=citation_s,
            reference_pressure_Pa=Pstd,
        )

    raise CatalogCompileError(f"{name}: unsupported thermo family {fam!r}")


def _validate_balanced_reaction(species_id: str, reaction: Mapping[str, Any]) -> None:
    reactants = reaction.get("reactants")
    products = reaction.get("products")
    if not isinstance(reactants, list) or not reactants:
        raise CatalogCompileError(f"{species_id}: reaction requires reactants")
    if not isinstance(products, list) or not products:
        raise CatalogCompileError(f"{species_id}: reaction requires products")
    balance: dict[str, float] = {}
    for sign, participants in ((-1.0, reactants), (1.0, products)):
        for item in participants:
            participant = _mapping(item, f"{species_id}.reaction participant")
            formula = _required_string(
                participant.get("formula"), f"{species_id}.reaction.formula"
            )
            amount = _finite_positive(
                participant.get("stoichiometry"),
                f"{species_id}.reaction.stoichiometry",
            )
            for element, count in _formula_atoms(formula).items():
                balance[element] = balance.get(element, 0.0) + sign * amount * count
    unbalanced = {key: value for key, value in balance.items() if abs(value) > 1.0e-9}
    if unbalanced:
        raise CatalogCompileError(
            f"{species_id}: source reaction is not atom balanced: {unbalanced}"
        )


def _formula_atoms(formula: str) -> dict[str, float]:
    cleaned = _PHASE_SUFFIX.sub("", formula.strip())
    matches = list(re.finditer(r"([A-Z][a-z]?)(\d+(?:\.\d+)?|\.\d+)?", cleaned))
    if not matches or "".join(match.group(0) for match in matches) != cleaned:
        raise CatalogCompileError(f"unsupported reaction formula {formula!r}")
    atoms: dict[str, float] = {}
    for match in matches:
        atoms[match.group(1)] = atoms.get(match.group(1), 0.0) + float(
            match.group(2) or 1.0
        )
    return atoms
