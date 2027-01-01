"""Shared pressure refusals, scalar validation and reference conversion."""

from __future__ import annotations

import math
from typing import Any


class VaporPressureComputationError(RuntimeError):
    """Raised when vapor-pressure math cannot produce an authoritative value."""


class _VaporPressureComputationOverflowError(
    VaporPressureComputationError, OverflowError
):
    """Keep typed non-finite refusals catchable where the base overflowed."""


class _VaporPressureComputationZeroDivisionError(
    VaporPressureComputationError, ZeroDivisionError
):
    """Keep typed non-finite refusals catchable where the base divided by zero."""


class VaporPressureNumericalOverflowError(OverflowError):
    """Typed recipe-physics overflow from vapor-pressure exponentiation."""


class EllinghamPressureRefusal(ValueError):
    """Typed refusal: cannot prove P_eff without inventing a silent zero.

    Callers must not convert this into P_eff=0.0 / evolves=False without an
    independent physical proof of nonvolatility.
    """


def _nonfinite_error(
    value: object,
    *,
    species: str,
    field: str,
    overflow_compatible: bool = False,
    zero_division_compatible: bool = False,
) -> VaporPressureComputationError:
    error_type = VaporPressureComputationError
    if overflow_compatible:
        error_type = _VaporPressureComputationOverflowError
    elif zero_division_compatible:
        error_type = _VaporPressureComputationZeroDivisionError
    return error_type(
        f"vapor_pressure_nonfinite: species={species} field={field} "
        f"value={value!r}"
    )


def _require_finite_vapor_value(
    value: object,
    *,
    species: str,
    field: str,
) -> float:
    try:
        checked = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise _nonfinite_error(value, species=species, field=field) from exc
    if not math.isfinite(checked):
        raise _nonfinite_error(value, species=species, field=field)
    return checked


def _pow10_pressure_or_raise(
    log_pressure: float,
    *,
    species: str,
    field: str,
) -> float:
    try:
        pressure = 10.0 ** float(log_pressure)
    except OverflowError as exc:
        raise VaporPressureNumericalOverflowError(
            f"vapor_pressure_numerical_overflow: species={species} field={field} "
            f"log_pressure={log_pressure!r}"
        ) from exc
    return _require_finite_vapor_value(
        pressure,
        species=species,
        field=field,
    )


def _range_tuple(value: Any) -> tuple[float, float] | None:
    if not value or len(value) != 2:
        return None
    try:
        return float(value[0]), float(value[1])
    except (TypeError, ValueError):
        return None


def _physical_pO2_bar(pO2_bar: float) -> float:
    """Delegate supplied oxygen admission and notices to the O2 owner."""
    from simulator.vapour_rail.channels import validate_physical_pO2_bar

    try:
        return validate_physical_pO2_bar(pO2_bar)
    except ValueError as exc:
        raise EllinghamPressureRefusal(str(exc)) from exc
