"""Shared row evaluator for the legacy and compiled gas pressure paths."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import math
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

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

if TYPE_CHECKING:
    from simulator.chemistry.activity_swap import ActivitySwapMap


class GasRowEvaluation(NamedTuple):
    pressure_Pa: float
    activity_factor: float
    pO2_scaled: bool
    out_of_range: bool
    status: str | None = None
    acquisition_flag: str | None = None
    compiled_evaluation: Any = None
    extrapolation_notice: Any = None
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
    activity_map: ActivitySwapMap | None = None,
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
        def compiled_factor(replacement: float | None = None) -> float:
            if activity_factor_activity is None:
                return 1.0
            activity = activity_factor_activity if replacement is None else replacement
            return _activity_factor(activity, exponent)

        activity_factor = compiled_factor()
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

        def evaluate_compiled(
            component_activity: float, activity_factor: float, *, alternate: bool = False
        ) -> GasRowEvaluation:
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
            _require_finite_vapor_value(
                activity_factor, species=row_species, field=nonfinite_field,
            )
            endpoint = getattr(evaluation, "numerical_status", None) if alternate else None
            return GasRowEvaluation(
                pressure_Pa=pressure,
                activity_factor=activity_factor,
                pO2_scaled=bool(oxygen_exponent),
                out_of_range=bool(evaluation.out_of_range),
                status=endpoint or (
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

        result = evaluate_compiled(component_activity, activity_factor)
        if activity_map is None:
            return result

        def evaluate_swap(activity: float) -> GasRowEvaluation:
            paired = evaluate_compiled(
                activity, compiled_factor(activity), alternate=True
            )
            # The log-space catalog can mask a zero linear oxygen factor.
            if paired.pO2_scaled:
                potential = _named_oxygen_potential(
                    channel, oxygen_value, temperature, row.pO2_reference_bar
                )
                factor = _named_oxygen_factor(
                    potential, row.pO2_reference_bar, oxygen_exponent,
                    term=getattr(row, "o2_channel_term", None),
                )
                paired = paired._replace(oxygen_factor=factor)
            return paired

        return _paired_evaluation(
            row, row_species, temperature, component_activity, result,
            activity_map, oxygen_channels_bar, channel, evaluate_swap, compiled=True,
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
    potential = None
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
            potential = _named_oxygen_potential(
                channel, oxygen_value, temperature, pO2_reference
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
                    oxygen_factor = _named_oxygen_factor(
                        potential, pO2_reference, oxygen_exponent
                    )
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

    result = GasRowEvaluation(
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

    if activity_map is None:
        return result

    if potential is not None:
        result = result._replace(
            extrapolation_notice=potential.observation_or_setpoint_receipt.get(
                "extrapolation_notice"
            )
        )

    def evaluate_legacy_swap(activity: float) -> GasRowEvaluation:
        return evaluate_gas_row_Pa(
            row, temperature,
            activity_callback=lambda: activity,
            oxygen_channels_bar=oxygen_channels_bar,
            oxygen_channel=oxygen_channel,
            species=row_species,
            reference_pressure_kind=reference_pressure_kind,
            reference_pressure_Pa=reference_pressure,
            reference_pressure_policy=reference_pressure_policy,
            reference_pressure_field=reference_pressure_field,
            nonfinite_field=nonfinite_field,
            activity_nonfinite_field=activity_nonfinite_field,
            oxygen_nonfinite_field=oxygen_nonfinite_field,
            sio_nonfinite_field=sio_nonfinite_field,
            activity_exponent=exponent,
            pO2_exponent=pO2_exponent,
            pO2_reference_bar=pO2_reference_bar,
            sio_reference_fallback_bar=sio_reference_fallback_bar,
            sio_reference_floor_bar=sio_reference_floor_bar,
        )

    return _paired_evaluation(
        row, row_species, temperature, component_activity, result,
        activity_map, oxygen_channels_bar, oxygen_channel, evaluate_legacy_swap, compiled=False,
    )


def _named_oxygen_potential(
    channel: str | None, oxygen_value: float, temperature: float, reference: float,
) -> Any:
    from simulator.vapour_rail.channels import (
        LEGACY_FO2_PLANE,
        REACTION_PLANE_TRANSPORT_HEADSPACE,
        o2_potential_from_pO2_bar,
    )

    return o2_potential_from_pO2_bar(
        pO2_bar=oxygen_value,
        temperature_K=temperature,
        reaction_plane=LEGACY_FO2_PLANE.get(
            str(channel), REACTION_PLANE_TRANSPORT_HEADSPACE
        ),
        pO2_reference_bar=reference,
    )


def _named_oxygen_factor(
    potential: Any, reference: float, exponent: float, *, term: Any = None,
) -> float:
    from simulator.vapour_rail.channels import (
        channel_linear_mass_action_factor,
        compile_o2_channel_term,
    )

    if term is None:
        term = compile_o2_channel_term(
            signed_nu_o2=-exponent,
            target_nu=1.0,
            reaction_plane=potential.reaction_plane,
            pO2_reference_bar=reference,
        )
    return channel_linear_mass_action_factor(term, potential)


def _paired_evaluation(
    row: Any,
    species: str,
    temperature: float,
    built_in: float,
    baseline: GasRowEvaluation,
    activity_map: ActivitySwapMap,
    oxygen_channels_bar: Mapping[str, float],
    oxygen_channel: str | None,
    evaluate: Callable[[float], GasRowEvaluation],
    *,
    compiled: bool,
) -> GasRowEvaluation:
    from simulator.chemistry.activity_swap import (
        evaluate_alternate,
        record_activity_swap,
        resolve_activity_swap,
    )

    resolution = resolve_activity_swap(
        row,
        species=species,
        built_in_activity=built_in,
        activity_map=activity_map,
        temperature_K=temperature,
        oxygen_channel=oxygen_channel,
        pO2_exponent=baseline.pO2_exponent,
        activity_exponent=baseline.activity_exponent,
    )
    resolution, alternate = evaluate_alternate(resolution, evaluate)
    result = alternate if alternate is not None else baseline
    if not compiled:
        result = result._replace(extrapolation_notice=baseline.extrapolation_notice)
    exposure = {
        "out_of_range": result.out_of_range,
        "extrapolation_notice": result.extrapolation_notice,
    }
    if compiled:
        from simulator.vapour_rail.instrumentation import apply_public_carrier_notices

        apply_public_carrier_notices(exposure, result.compiled_evaluation)
        exposure.update(status=result.status, acquisition_flag=result.acquisition_flag)
    record_activity_swap(
        activity_map, resolution,
        species=species,
        temperature_K=temperature,
        oxygen_channels_bar=oxygen_channels_bar,
        baseline_pressure_Pa=baseline.pressure_Pa,
        swap_pressure_Pa=result.pressure_Pa if resolution.admitted else None,
        row_disposition="out_of_range" if result.out_of_range else "in_range",
        exposure=exposure,
    )
    return baseline
