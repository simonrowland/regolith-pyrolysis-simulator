"""Shared row evaluator for the legacy and compiled gas pressure paths."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import math
from typing import Any, Literal, NamedTuple

from engines.antoine import _antoine_log10_pressure, _read_antoine_coefficients
from simulator.chemistry.vapor_pressure_common import (
    VaporPressureComputationError,
    VaporPressureNumericalOverflowError,
    _nonfinite_error,
    _physical_pO2_bar,
    _pow10_pressure_or_raise,
    _range_tuple,
    _require_finite_vapor_value,
)

ReferencePressureKind = Literal[
    "antoine", "standard_pressure", "compiled_catalog"
]


class GasRowEvaluation(NamedTuple):
    pressure_Pa: float
    activity_factor: float
    pO2_scaled: bool
    out_of_range: bool
    status: str | None = None
    acquisition_flag: str | None = None
    compiled_evaluation: Any = None
    oxygen_factor: float = 1.0
    reference_pressure_Pa: float | None = None
    activity_exponent: float = 0.0
    pO2_exponent: float = 0.0
    reference_pressure_kind: ReferencePressureKind | None = None


class GasRowReferencePressureRefusal(ValueError):
    """A caller's named reference-pressure admission policy refused P_ref."""


def _sio_oxygen_pressure_factor(pO2_bar: float, reference_bar: float) -> float:
    """SiO2(l) -> SiO(g) + 1/2 O2 continuation at the row reference."""

    from simulator.vapour_rail.channels import _log_oxygen_ratio

    oxygen = _physical_pO2_bar(pO2_bar)
    # Premise: K = (P_SiO/P0)*(pO2/P0)**(1/2)/a_SiO2. Algebra at fixed
    # temperature/activity: P/P_ref = sqrt(p_ref/pO2). Units: bar/bar is
    # dimensionless. Sanity: pO2=p_ref leaves pressure unchanged; reducing
    # pO2 by 100 raises SiO pressure by 10. Keep direct sqrt IEEE behavior
    # whenever representable and the log form only for quotient under/overflow.
    ratio = reference_bar / oxygen
    return (
        math.sqrt(ratio)
        if 0.0 < ratio < math.inf
        else math.exp(0.5 * _log_oxygen_ratio(reference_bar, oxygen))
    )


def _legacy_reference_pressure_Pa(
    row: Mapping[str, Any],
    temperature_K: float,
    *,
    reference_pressure_Pa: float | None,
    reference_antoine: Mapping[str, Any] | None,
    reference_pressure_policy: Literal[
        "finite_float", "log10_pa_le_308", "diagnostic_finite"
    ],
    species: str,
    reference_pressure_field: str,
) -> float:
    if reference_pressure_Pa is not None:
        return _require_finite_vapor_value(
            reference_pressure_Pa,
            species=species,
            field=reference_pressure_field,
        )

    coefficients = (
        reference_antoine
        if reference_antoine is not None
        else row.get("antoine")
    )
    if not isinstance(coefficients, Mapping):
        raise ValueError("legacy gas row requires reference pressure or Antoine row")
    A, B, C = _read_antoine_coefficients(coefficients)
    # Premise: this Antoine row defines its reference pressure in Pa.
    # Algebra: log10(P_ref/Pa) = A - B/(T_K + C), then P_ref = 10**log10(P_ref/Pa) Pa.
    # Units: A and the quotient are dimensionless; B and T_K+C are kelvin.
    # Sanity: A=2, B=C=0 gives P_ref=100 Pa at every temperature.
    log_pressure = _antoine_log10_pressure(
        A, B, C, float(temperature_K)
    )
    if reference_pressure_policy == "log10_pa_le_308" and (
        not math.isfinite(log_pressure) or log_pressure > 308.0
    ):
        raise GasRowReferencePressureRefusal(
            "Antoine reference pressure unavailable under "
            "log10(P/Pa) <= 308 admission policy"
        )
    try:
        return _pow10_pressure_or_raise(
            log_pressure, species=species, field=reference_pressure_field
        )
    except VaporPressureNumericalOverflowError as exc:
        if reference_pressure_policy != "diagnostic_finite":
            raise
        raise VaporPressureComputationError(
            f"vapor_pressure_nonfinite: species={species} "
            f"field={reference_pressure_field}"
        ) from exc


def gas_row_activity_exponent(
    row: Any,
    override: float | None = None,
    *,
    policy: Literal["row", "legacy_oxide", "oxide_vapor"] = "row",
) -> float:
    if override is not None:
        return float(override)
    if not isinstance(row, Mapping):
        return float(getattr(row, "activity_exponent", 0.0) or 0.0)
    if policy == "legacy_oxide":
        # The standard-reaction walks historically used ``value or 1.0``.
        raw = row.get("oxide_activity_exponent", 1.0) or 1.0
    elif policy == "oxide_vapor":
        # The oxide-vapor walk preserved an explicitly declared zero power.
        return float(row.get("oxide_activity_exponent", 1.0))
    else:
        raw = row.get("activity_exponent", row.get("oxide_activity_exponent", 1.0))
    return (
        1.0
        if raw is None or raw == ""
        else float(raw)
    )


def gas_row_pO2_exponent(
    row: Any,
    override: float | None = None,
) -> float:
    if override is not None:
        return float(override)
    raw = (
        getattr(row, "pO2_exponent", 0.0)
        if not isinstance(row, Mapping)
        else row.get("pO2_exponent", 0.0)
    )
    return float(raw or 0.0)


def gas_row_valid_range_K(
    row: Mapping[str, Any],
    reference_antoine: Mapping[str, Any] | None,
    *,
    default_range_K: tuple[float, float] | None = None,
) -> tuple[float, float] | None:
    """Legacy bounds use valid_range_K only. Compiled rows own their domain."""
    bounds = (reference_antoine or {}).get("valid_range_K")
    if bounds is None:
        bounds = row.get("valid_range_K", default_range_K)
    return _range_tuple(bounds)


def _activity_factor(activity: float, exponent: float) -> float:
    return max(float(activity), 0.0) ** exponent


def gas_row_range_warning(
    species: str, source: str, low: float, high: float, temperature_K: float
) -> str:
    """The metal and reaction rails share the same range and precision."""
    return (
        f"{species} {source} extrapolated beyond valid_range_K "
        f"[{low:g}, {high:g}] at {temperature_K:.3f} K"
    )


def evaluate_gas_row_Pa(
    row: Any,
    temperature_K: float,
    *,
    activity_callback: Callable[[], float],
    oxygen_channels_bar: Mapping[str, float],
    reference_pressure_kind: ReferencePressureKind,
    activity_factor_activity: float | None = None,
    reference_pressure_Pa: float | None = None,
    reference_antoine: Mapping[str, Any] | None = None,
    reference_pressure_policy: Literal[
        "finite_float", "log10_pa_le_308", "diagnostic_finite"
    ] = "finite_float",
    reference_pressure_field: str = "P_reference_Antoine_Pa",
    species: str | None = None,
    nonfinite_field: str = "P_eq_Pa",
    activity_nonfinite_field: str | None = None,
    oxygen_nonfinite_field: str | None = None,
    sio_nonfinite_field: str | None = None,
    activity_exponent: float | None = None,
    pO2_exponent: float | None = None,
    pO2_reference_bar: float | None = None,
    oxygen_channel: str | None = None,
    sio_reference_fallback_bar: float | None = None,
    sio_reference_floor_bar: float | None = None,
) -> GasRowEvaluation:
    """Evaluate one compiled or legacy gas row without choosing its activity.

    Premise: a row's reference pressure is defined at unit source activity and
    its declared oxygen reference pressure. Algebra: ``P = P_ref * a**nu_a *
    (pO2 / pO2_ref)**nu_O2``. Activity and oxygen ratios are dimensionless, so
    ``P`` remains Pa. Sanity: unit activity at the reference oxygen pressure
    returns ``P_ref``; halving activity with ``nu_a=2`` quarters pressure.

    Compiled rows own their reference term, exponents, oxygen channel,
    temperature domain and extrapolation policy. Legacy rows use this same
    resolver for Antoine ``P_ref(T)`` and row exponents. An explicit reference
    pressure or coefficient block is a named
    caller policy, used for reconstructed and selected sidecar references.
    Callers identify non-Antoine references so provenance does not label them
    as Antoine values.
    """

    row_species = (
        species
        or getattr(row, "species_id", None)
        or (row.get("species") if isinstance(row, Mapping) else None)
        or "<unknown>"
    )
    compiled_evaluate = getattr(row, "evaluate", None)
    if callable(compiled_evaluate):
        # Compiled rows own their input refusal and payload. In particular,
        # their evaluator raises CatalogCompileError for a bad temperature.
        temperature = temperature_K
    else:
        temperature = float(temperature_K)
        if not math.isfinite(temperature) or temperature <= 0.0:
            # Negative T could previously publish a finite Antoine value; the
            # typed refusal closes that invalid-input hole without moving valid values.
            raise GasRowReferencePressureRefusal(
                "temperature_K must be finite and positive"
            )
    if callable(compiled_evaluate):
        exponent = gas_row_activity_exponent(row)
        oxygen_exponent = gas_row_pO2_exponent(row)
        # Only provider provenance requests this linear factor. The catalog
        # can return finite log-space pressures even when the factor overflows.
        activity_factor = 1.0
        if activity_factor_activity is not None:
            activity_factor = _activity_factor(activity_factor_activity, exponent)
        component_activity = (
            float(activity_callback())
            if exponent
            else 1.0
        )
        channel = getattr(row, "oxygen_fugacity_channel", None)
        # Even zero-power rows use transport oxygen for catalog notices.
        # Dropping this input loses warnings before later rows can overflow.
        if channel is None and not oxygen_exponent:
            oxygen_value = oxygen_channels_bar.get("transport_headspace")
        else:
            oxygen_value = float(oxygen_channels_bar[channel or "transport_headspace"])
        try:
            evaluation = compiled_evaluate(
                temperature,
                source_activity=component_activity,
                pO2_bar=oxygen_value,
            )
        except OverflowError:
            raise _nonfinite_error(
                "overflow",
                species=row_species,
                field=nonfinite_field,
                overflow_compatible=True,
            )
        pressure = _require_finite_vapor_value(
            evaluation.pressure_pa,
            species=row_species,
            field=nonfinite_field,
        )
        if not math.isfinite(activity_factor):
            raise _nonfinite_error(
                activity_factor,
                species=row_species,
                field=nonfinite_field,
            )
        return GasRowEvaluation(
            pressure_Pa=pressure,
            activity_factor=activity_factor,
            pO2_scaled=bool(oxygen_exponent),
            out_of_range=bool(evaluation.out_of_range),
            status=(
                None if evaluation.status is None else str(evaluation.status)
            ),
            acquisition_flag=(
                None
                if evaluation.acquisition_flag is None
                else str(evaluation.acquisition_flag)
            ),
            compiled_evaluation=evaluation,
            activity_exponent=exponent,
            pO2_exponent=oxygen_exponent,
            reference_pressure_kind="compiled_catalog",
        )

    if not isinstance(row, Mapping):
        raise TypeError("gas row must be a compiled evaluator or a mapping")

    reference_pressure = _legacy_reference_pressure_Pa(
        row,
        temperature,
        reference_pressure_Pa=reference_pressure_Pa,
        reference_antoine=reference_antoine,
        reference_pressure_policy=reference_pressure_policy,
        species=row_species,
        reference_pressure_field=reference_pressure_field,
    )
    component_activity = float(activity_callback())
    exponent = gas_row_activity_exponent(row, activity_exponent, policy="legacy_oxide")

    # Standard reactions admit the oxygen channel before the activity power.
    # Ellingham and callers naming an intermediate field form it first.
    def activity_product() -> tuple[float, float]:
        factor = _activity_factor(component_activity, exponent)
        return factor, reference_pressure * factor

    product = None
    if activity_nonfinite_field is not None:
        product = activity_product()
        _require_finite_vapor_value(
            product[1], species=row_species, field=activity_nonfinite_field
        )
    elif reference_pressure_policy == "log10_pa_le_308":
        product = activity_product()

    oxygen_exponent = gas_row_pO2_exponent(row, pO2_exponent)
    sio_legacy_pressure_branch = (
        row_species == "SiO"
        and not oxygen_exponent
        and sio_reference_fallback_bar is not None
    )
    if sio_legacy_pressure_branch:
        oxygen_exponent = -0.5
    pO2_scaled = bool(oxygen_exponent)
    oxygen_factor = 1.0
    if pO2_scaled:
        channel = (
            oxygen_channel
            if oxygen_channel is not None
            else row.get("oxygen_fugacity_channel")
        )
        if channel == "pO2":
            channel = None
        oxygen_value = float(
            oxygen_channels_bar[channel]
            if channel is not None
            else oxygen_channels_bar["pO2"]
        )
        if sio_legacy_pressure_branch:
            raw_reference = (
                pO2_reference_bar
                if pO2_reference_bar is not None
                else row.get("pO2_reference_bar", sio_reference_fallback_bar)
            )
            pO2_reference = float(raw_reference or sio_reference_fallback_bar)
            if sio_reference_floor_bar is not None:
                pO2_reference = max(sio_reference_floor_bar, pO2_reference)
        else:
            raw_reference = (
                pO2_reference_bar
                if pO2_reference_bar is not None
                else row.get("pO2_reference_bar", 1.0)
            )
            pO2_reference = max(1e-30, float(raw_reference or 1.0))
        if channel is not None:
            from simulator.vapour_rail.channels import (
                LEGACY_FO2_PLANE,
                REACTION_PLANE_TRANSPORT_HEADSPACE,
                channel_linear_mass_action_factor,
                compile_o2_channel_term,
                o2_potential_from_pO2_bar,
            )

            plane = LEGACY_FO2_PLANE.get(
                str(channel), REACTION_PLANE_TRANSPORT_HEADSPACE
            )
            potential = o2_potential_from_pO2_bar(
                pO2_bar=oxygen_value,
                temperature_K=temperature,
                reaction_plane=plane,
                pO2_reference_bar=pO2_reference,
            )

    activity_factor, pressure_Pa = product or activity_product()
    if pO2_scaled:
        field = (
            sio_nonfinite_field if sio_legacy_pressure_branch else oxygen_nonfinite_field
        )
        nonfinite_field = field or nonfinite_field
        if channel is None and not sio_legacy_pressure_branch:
            # Scalar walks historically propagate raw power exceptions.
            oxygen_factor = (oxygen_value / pO2_reference) ** oxygen_exponent
        else:
            try:
                if sio_legacy_pressure_branch:
                    oxygen_factor = _sio_oxygen_pressure_factor(
                        oxygen_value, pO2_reference
                    )
                else:
                    term = compile_o2_channel_term(
                        signed_nu_o2=-oxygen_exponent,
                        target_nu=1.0,
                        reaction_plane=plane,
                        pO2_reference_bar=pO2_reference,
                    )
                    oxygen_factor = channel_linear_mass_action_factor(term, potential)
            except (OverflowError, ZeroDivisionError) as exc:
                # These raw arithmetic failures remain catchable by base type.
                raise _nonfinite_error(
                    math.inf,
                    species=row_species,
                    field=nonfinite_field,
                    overflow_compatible=isinstance(exc, OverflowError),
                    zero_division_compatible=isinstance(exc, ZeroDivisionError),
                )
        pressure_Pa *= oxygen_factor

    if reference_pressure_policy != "log10_pa_le_308":
        # A negative scalar oxygen raised to a fractional power can be
        # complex. Preserve the original product in the typed field payload.
        pressure_Pa = _require_finite_vapor_value(
            pressure_Pa, species=row_species, field=nonfinite_field
        )
    elif not math.isfinite(pressure_Pa):
        # The Ellingham Antoine rails used to return inf or nan from a
        # product. Their typed refusal remains catchable as OverflowError.
        raise _nonfinite_error(
            pressure_Pa,
            species=row_species,
            field=nonfinite_field,
            overflow_compatible=True,
        )

    return GasRowEvaluation(
        pressure_Pa=pressure_Pa,
        activity_factor=activity_factor,
        pO2_scaled=pO2_scaled,
        out_of_range=False,  # Legacy callers admit and report ranges separately.
        oxygen_factor=oxygen_factor,
        reference_pressure_Pa=reference_pressure,
        activity_exponent=exponent,
        pO2_exponent=oxygen_exponent,
        reference_pressure_kind=reference_pressure_kind,
    )
