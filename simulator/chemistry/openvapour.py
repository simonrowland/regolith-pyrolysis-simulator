"""Gas row wiring for legacy oxygen admission and paired activity diagnostics."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from openvapour.gas_row import (
    GasRowEvaluation,
    GasRowReferencePressureRefusal,
    ReferencePressureKind,
    _legacy_reference_pressure_Pa,
    evaluate_gas_row_Pa as _evaluate_gas_row_Pa,
    gas_row_activity_exponent,
    gas_row_pO2_exponent,
    gas_row_range_warning,
    gas_row_valid_range_K,
)
from simulator.chemistry.vapor_pressure_common import _physical_pO2_bar

if TYPE_CHECKING:
    from simulator.chemistry.activity_swap import ActivitySwapMap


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
    from simulator.vapour_rail.channels import o2_potential_from_pO2_bar

    return _evaluate_gas_row_Pa(
        row, temperature_K,
        activity_callback=activity_callback,
        oxygen_channels_bar=oxygen_channels_bar,
        reference_pressure_kind=reference_pressure_kind,
        activity_factor_activity=activity_factor_activity,
        reference_pressure_Pa=reference_pressure_Pa,
        reference_antoine=reference_antoine,
        reference_pressure_policy=reference_pressure_policy,
        reference_pressure_field=reference_pressure_field,
        species=species,
        nonfinite_field=nonfinite_field,
        activity_nonfinite_field=activity_nonfinite_field,
        oxygen_nonfinite_field=oxygen_nonfinite_field,
        sio_nonfinite_field=sio_nonfinite_field,
        activity_exponent=activity_exponent,
        pO2_exponent=pO2_exponent,
        pO2_reference_bar=pO2_reference_bar,
        oxygen_channel=oxygen_channel,
        sio_reference_fallback_bar=sio_reference_fallback_bar,
        sio_reference_floor_bar=sio_reference_floor_bar,
        physical_pO2_bar=_physical_pO2_bar,
        o2_potential_from_pO2_bar=o2_potential_from_pO2_bar,
        paired_evaluation=(
            partial(_paired_evaluation, activity_map=activity_map)
            if activity_map is not None else None
        ),
    )


def _paired_evaluation(
    row: Any,
    species: str,
    temperature: float,
    built_in: float,
    baseline: GasRowEvaluation,
    oxygen_channels_bar: Mapping[str, float],
    oxygen_channel: str | None,
    evaluate: Callable[[float], GasRowEvaluation],
    *,
    activity_map: ActivitySwapMap,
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
