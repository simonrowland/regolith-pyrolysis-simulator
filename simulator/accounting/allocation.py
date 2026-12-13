"""Shared weighted allocation for ledger provenance and wall destinations."""

from __future__ import annotations

import math
from collections.abc import Iterable

from simulator.physical_constants import AVOGADRO

# Premise: allocations below one atom have no physical meaning. Algebra:
# N_A = 6.02214076e23 mol^-1 is exact by SI 2019, so one atom is
# 1/N_A mol = 1.66053907e-24 mol. Units are mol of atoms.
ONE_ATOM_MOL = 1.0 / AVOGADRO


def scale_weighted_parts(
    total: float,
    weights: Iterable[float],
    *,
    moles_per_unit: float | None = 1.0,
    forced_index: int | None = None,
) -> list[float]:
    """Allocate a total by weights, folding sub-atom parts into the largest.

    The product/quotient is evaluated with binary exponents so an intermediate
    ratio cannot underflow a representable part. Dimensioned callers pass the
    conversion from their output unit to mol; dimensionless share callers pass
    ``None`` after physical parts have already been floored. ``forced_index``
    preserves a named origin at or above one atom and lets the same floor fold
    a smaller amount into the largest weighted origin.
    """
    values = [float(weight) for weight in weights]
    total = float(total)
    weight_total = math.fsum(values)
    if total <= 0.0 or weight_total <= 0.0:
        return [0.0 for _ in values]
    if moles_per_unit is not None and moles_per_unit <= 0.0:
        raise ValueError("moles_per_unit must be positive or None")

    parts: list[float] = []
    for weight in values:
        if weight <= 0.0:
            parts.append(0.0)
            continue
        total_mantissa, total_exponent = math.frexp(total)
        weight_mantissa, weight_exponent = math.frexp(weight)
        sum_mantissa, sum_exponent = math.frexp(weight_total)
        mantissa = (total_mantissa * weight_mantissa) / sum_mantissa
        parts.append(
            math.ldexp(
                mantissa,
                total_exponent + weight_exponent - sum_exponent,
            )
        )

    # Pick the largest route by its input weight, which remains reliable when
    # several tiny scaled parts round to zero.
    largest = max(range(len(values)), key=lambda index: values[index])
    if forced_index is not None:
        if not 0 <= forced_index < len(values):
            raise ValueError("forced_index must identify one of the weighted parts")
        if moles_per_unit is None:
            raise ValueError("forced_index requires a physical mol unit")
        atom_floor = ONE_ATOM_MOL / float(moles_per_unit)
        retained_index = forced_index if total >= atom_floor else largest
        parts = [0.0 for _ in values]
        parts[retained_index] = total
    elif moles_per_unit is not None:
        atom_floor = ONE_ATOM_MOL / float(moles_per_unit)
        folded = math.fsum(
            part
            for index, part in enumerate(parts)
            if index != largest and part < atom_floor
        )
        parts = [
            0.0
            if index != largest and part < atom_floor
            else part
            for index, part in enumerate(parts)
        ]
        parts[largest] = math.fsum((parts[largest], folded))

    # Put the rounded total residue on the largest part, then advance it by
    # ULPs only when that is needed to make math.fsum close exactly.
    parts[largest] += total - math.fsum(parts)
    closed_total = math.fsum(parts)
    while closed_total != total:
        direction = math.inf if closed_total < total else -math.inf
        candidate = math.nextafter(parts[largest], direction)
        if candidate <= 0.0 or not math.isfinite(candidate):
            break
        candidate_total = math.fsum((
            *parts[:largest], candidate, *parts[largest + 1 :]
        ))
        if candidate_total == total:
            parts[largest] = candidate
            break
        crossed = (
            closed_total < total < candidate_total
            or candidate_total < total < closed_total
        )
        if crossed:
            if abs(candidate_total - total) < abs(closed_total - total):
                parts[largest] = candidate
            break
        parts[largest] = candidate
        closed_total = candidate_total
    return parts
