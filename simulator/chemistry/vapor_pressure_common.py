"""Translate oxygen validation errors at the Ellingham boundary."""

from __future__ import annotations

from openvapour.vapor_pressure_common import (
    EllinghamPressureRefusal,
    VaporPressureComputationError,
    VaporPressureNumericalOverflowError,
    _VaporPressureComputationOverflowError,
    _VaporPressureComputationZeroDivisionError,
    _nonfinite_error,
    _pow10_pressure_or_raise,
    _range_tuple,
    _require_finite_vapor_value,
)


def _physical_pO2_bar(pO2_bar: float) -> float:
    """Delegate supplied oxygen admission and notices to the O2 owner."""
    from simulator.vapour_rail.channels import validate_physical_pO2_bar

    try:
        return validate_physical_pO2_bar(pO2_bar)
    except ValueError as exc:
        raise EllinghamPressureRefusal(str(exc)) from exc
