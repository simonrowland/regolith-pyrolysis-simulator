"""Native ThermoEngine MELTS session and solve results."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional


class ThermoEngineFO2UndefinedError(ValueError):
    """A finite fO2 diagnostic is physically undefined (zero-ferric liquid).

    Row-local: Kress91 cannot echo a finite log fO2 at Fe2O3 == 0. The
    child process may already be dead, but the parent transport handle
    is still the live adapter. Not evidence the adapter is missing.
    """

    backend_failure_category = 'not_converged'
    backend_status_reason = 'thermoengine_fo2_undefined'
    backend_failure_reason_code = backend_status_reason

class ThermoEngineNonFiniteField(ValueError):
    """A required ThermoEngine numeric field was NaN or infinite.

    Row-local: the child process may already be dead, but the parent
    transport handle is still the live adapter. Not evidence the
    adapter is missing.
    """

    backend_failure_category = 'not_converged'
    backend_status_reason = 'thermoengine_nonfinite_field'
    backend_failure_reason_code = backend_status_reason


class ThermoEngineNotConvergedError(RuntimeError):
    """Native ThermoEngine solve failed, returned nothing, or raised.

    Row-local solver outcome. The parent transport handle stays. This
    is not a programming error and not adapter absence.
    """

    backend_failure_category = 'not_converged'
    backend_status_reason = 'not_converged'
    backend_failure_reason_code = backend_status_reason

class ThermoEngineRefusalCause(str, Enum):
    """Closed set of ThermoEngine row-local refusal causes.

    Status is derived from the token. A new refusal mode must add a
    member here — classifiers have no default that inherits a sibling
    token, and an unclassified cause raises. The engine-absence token
    is import-time forbidden.
    """

    FO2_OUTSIDE_ATTAINABLE_BRACKET = 'fo2_outside_attainable_bracket'
    FO2_ECHO_OUTSIDE_TOLERANCE = 'fo2_echo_outside_tolerance'
    FO2_REQUIRES_IRON = 'fo2_requires_iron'
    FO2_SEED_NOT_INTERIOR = 'fo2_seed_not_interior'
    FO2_NONMONOTONIC_BUFFERED = 'fo2_nonmonotonic_buffered'
    FO2_BRACKET_COLLAPSED = 'fo2_bracket_collapsed'
    FO2_IMPOSE_OUTSIDE_TOLERANCE = 'fo2_impose_outside_tolerance'
    FO2_ECHO_REQUIRES_LIQUID = 'fo2_echo_requires_liquid'
    FO2_ECHO_NONFINITE = 'fo2_echo_nonfinite'
    FO2_TARGET_NOT_FINITE = 'fo2_target_not_finite'


REASON_BY_REFUSAL_CAUSE: Mapping[ThermoEngineRefusalCause, str] = {
    ThermoEngineRefusalCause.FO2_OUTSIDE_ATTAINABLE_BRACKET: (
        'ThermoEngine absolute fO2 target is outside the attainable '
        'Fe-redox bracket'
    ),
    ThermoEngineRefusalCause.FO2_ECHO_OUTSIDE_TOLERANCE: (
        'ThermoEngine absolute fO2 echo outside tolerance'
    ),
    ThermoEngineRefusalCause.FO2_REQUIRES_IRON: (
        'ThermoEngine cannot impose absolute fO2 without FeO/Fe2O3'
    ),
    ThermoEngineRefusalCause.FO2_SEED_NOT_INTERIOR: (
        'ThermoEngine Kress91 fO2 seed must have a positive finite '
        'ferric fraction below one'
    ),
    ThermoEngineRefusalCause.FO2_NONMONOTONIC_BUFFERED: (
        'ThermoEngine non-monotonic/buffered fO2 region'
    ),
    ThermoEngineRefusalCause.FO2_BRACKET_COLLAPSED: (
        'ThermoEngine fO2 bracket collapsed in ferric-fraction space '
        'before its fO2 width converged'
    ),
    ThermoEngineRefusalCause.FO2_IMPOSE_OUTSIDE_TOLERANCE: (
        'ThermoEngine failed to impose absolute fO2 within tolerance'
    ),
    ThermoEngineRefusalCause.FO2_ECHO_REQUIRES_LIQUID: (
        'ThermoEngine cannot echo imposed fO2 without a liquid phase'
    ),
    ThermoEngineRefusalCause.FO2_ECHO_NONFINITE: (
        'ThermoEngine returned a non-finite fO2 echo'
    ),
    ThermoEngineRefusalCause.FO2_TARGET_NOT_FINITE: (
        'ThermoEngine absolute fO2 target must be finite'
    ),
}

# Kernel / benchmark status derived from the token. Never the absence
# token. Category 2 (computed, unattainable / non-injective) is
# out_of_domain; category 1 (missing input / missing required couple)
# is refused. FO2_REQUIRES_IRON stays refused: Fe-free is a refused
# operation, not the empty-bracket case of the Fe-bearing walk.
STATUS_BY_REFUSAL_CAUSE: Mapping[ThermoEngineRefusalCause, str] = {
    ThermoEngineRefusalCause.FO2_OUTSIDE_ATTAINABLE_BRACKET: 'out_of_domain',
    ThermoEngineRefusalCause.FO2_ECHO_OUTSIDE_TOLERANCE: 'out_of_domain',
    ThermoEngineRefusalCause.FO2_REQUIRES_IRON: 'refused',
    ThermoEngineRefusalCause.FO2_SEED_NOT_INTERIOR: 'out_of_domain',
    ThermoEngineRefusalCause.FO2_NONMONOTONIC_BUFFERED: 'out_of_domain',
    ThermoEngineRefusalCause.FO2_BRACKET_COLLAPSED: 'out_of_domain',
    ThermoEngineRefusalCause.FO2_IMPOSE_OUTSIDE_TOLERANCE: 'out_of_domain',
    ThermoEngineRefusalCause.FO2_ECHO_REQUIRES_LIQUID: 'out_of_domain',
    ThermoEngineRefusalCause.FO2_ECHO_NONFINITE: 'out_of_domain',
    ThermoEngineRefusalCause.FO2_TARGET_NOT_FINITE: 'refused',
}

_ALLOWED_CAUSE_STATUSES = frozenset({'out_of_domain', 'refused'})

if set(REASON_BY_REFUSAL_CAUSE) != set(ThermoEngineRefusalCause):
    raise RuntimeError(
        'REASON_BY_REFUSAL_CAUSE must cover every '
        'ThermoEngineRefusalCause member'
    )
if set(STATUS_BY_REFUSAL_CAUSE) != set(ThermoEngineRefusalCause):
    raise RuntimeError(
        'STATUS_BY_REFUSAL_CAUSE must cover every '
        'ThermoEngineRefusalCause member'
    )
if 'unavailable' in set(STATUS_BY_REFUSAL_CAUSE.values()):
    raise RuntimeError(
        'ThermoEngineRefusalCause must not map to the engine-absence token'
    )
if not set(STATUS_BY_REFUSAL_CAUSE.values()) <= _ALLOWED_CAUSE_STATUSES:
    raise RuntimeError(
        'ThermoEngineRefusalCause status must be out_of_domain or refused'
    )


def _require_refusal_cause(
    cause: ThermoEngineRefusalCause | str,
) -> ThermoEngineRefusalCause:
    if isinstance(cause, ThermoEngineRefusalCause):
        return cause
    try:
        return ThermoEngineRefusalCause(cause)
    except ValueError as exc:
        raise RuntimeError(
            f'unclassified ThermoEngineRefusalCause {cause!r}; add a token'
        ) from exc


def refusal_reason(
    cause: ThermoEngineRefusalCause,
    *,
    requested: float | None = None,
    solved: float | None = None,
) -> str:
    """Human string derived from *cause*. No default template."""
    try:
        parent = REASON_BY_REFUSAL_CAUSE[cause]
    except KeyError as exc:
        raise RuntimeError(
            f'ThermoEngineRefusalCause {cause!r} has no reason template; '
            'add one when adding a token'
        ) from exc
    extras: list[str] = []
    if requested is not None:
        extras.append(f'requested={float(requested):g}')
    if solved is not None:
        extras.append(f'solved={float(solved):g}')
    if extras:
        return f'{parent}: {", ".join(extras)}'
    return parent


def _refusal_message(
    cause: ThermoEngineRefusalCause,
    *,
    requested: float | None = None,
    solved: float | None = None,
) -> str:
    return (
        f'{cause.value}: '
        f'{refusal_reason(cause, requested=requested, solved=solved)}'
    )


class ThermoEngineOutOfDomainError(ValueError):
    """Row-local typed refusal. Keep the parent transport handle.

    The human string and status token are derived from
    :class:`ThermoEngineRefusalCause`. This is never engine-absence.
    """

    def __init__(
        self,
        cause: ThermoEngineRefusalCause | str,
        *,
        requested: float | None = None,
        solved: float | None = None,
    ) -> None:
        self.cause = _require_refusal_cause(cause)
        self.requested = requested
        self.solved = solved
        super().__init__(
            _refusal_message(
                self.cause, requested=requested, solved=solved
            )
        )

    @property
    def backend_failure_category(self) -> str:
        return STATUS_BY_REFUSAL_CAUSE[self.cause]


def _thermoengine_repair_notice(
    site: str,
    *,
    field: str,
    item: str,
    action: str,
    reason: str,
    replacement: str | None = None,
) -> str:
    notice = (
        f'{site}:alphamelts_thermoengine_repaired '
        f'producer=ThermoEngine field={field} item={item!r} '
        f'action={action} reason={reason}'
    )
    if replacement is not None:
        notice += f' replacement={replacement}'
    return notice


@dataclass(frozen=True)
class ThermoEnginePayload:
    """Transport payload ready for ``AlphaMELTSBackend`` emission."""

    phases_present: tuple[str, ...] = ()
    phase_masses_kg: Mapping[str, float] = field(default_factory=dict)
    phase_compositions: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    phase_thermo: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    chem_potentials: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    phase_affinities: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    thermodynamic_basis: Mapping[str, Any] = field(default_factory=dict)
    liquid_density_kg_m3: Optional[float] = None
    system_enthalpy: Optional[float] = None
    system_entropy: Optional[float] = None
    system_volume: Optional[float] = None
    system_heat_capacity_Cp: Optional[float] = None
    system_dVdP_m3_bar: Optional[float] = None
    system_dVdT_m3_K: Optional[float] = None
    liquid_fraction: float = 0.0
    liquid_composition_wt_pct: Mapping[str, float] = field(default_factory=dict)
    activity_coefficients: Mapping[str, float] = field(default_factory=dict)
    fe_redox_split: Mapping[str, float] = field(default_factory=dict)
    solved_fO2_log: Optional[float] = None
    solved_fO2_reason: Optional[str] = None
    phase_universe_size: int = 0
    fO2_solve_count: int = 0
    solver_status: Optional[str] = None
    solver_converged: Optional[bool] = None
    solver_iterations: Optional[int] = None
    warnings: tuple[str, ...] = ()


class ThermoEngineSession:
    """Native state for one MELTS model."""

    def _finite_mapping(
        self,
        values: Mapping[str, Any],
        *,
        source: str = 'liquid_composition',
        repair_notices: list[str] | None = None,
    ) -> dict[str, float]:
        result: dict[str, float] = {}
        for key, value in dict(values or {}).items():
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(number):
                result[str(key)] = number
            elif repair_notices is not None:
                repair_notices.append(_thermoengine_repair_notice(
                    'SR05',
                    field=source,
                    item=str(key),
                    action='dropped',
                    reason='nonfinite_component',
                ))
        return result

    def _strict_finite_mapping(
        self,
        values: Mapping[str, Any],
        *,
        context: str,
    ) -> dict[str, float]:
        if not isinstance(values, Mapping):
            raise ValueError(
                f'{context} must be a mapping; got {type(values).__name__}'
            )
        return {
            str(key): self._strict_finite_float(
                value,
                context=f'{context} {key!r}',
            )
            for key, value in values.items()
        }

    @staticmethod
    def _strict_finite_float(value: Any, *, context: str) -> float:
        try:
            result = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f'{context} is not numeric: {value!r}') from exc
        if not math.isfinite(result):
            raise ThermoEngineNonFiniteField(
                f'{context} is not finite: {value!r}'
            )
        return result
