"""Native ThermoEngine MELTS session and solve results."""

from __future__ import annotations

import faulthandler
import hashlib
import json
import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Optional


class ThermoEngineFO2OmittedError(ValueError):
    """Solved fO2 was omitted without a typed proven-undefined reason.

    Row-local: the child returned a payload (failed assemblage or
    unexplained missing echo). The parent transport handle is still
    the live adapter. Not evidence the adapter is missing.
    """

    backend_failure_category = 'not_converged'
    backend_status_reason = 'thermoengine_fo2_omitted'
    backend_failure_reason_code = backend_status_reason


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


_MODEL_TO_THERMOENGINE = {
    'MELTSv1.0.2': ('1.0.2', 'v1.0'),
    'MELTSv1.1.0': ('1.1.0', 'v1.1'),
    'MELTSv1.2.0': ('1.2.0', 'v1.2'),
    'pMELTS': ('5.6.1', 'pMELTS'),
}


def native_call(call):
    """Run one bound ThermoEngine/ENKI call.

    Arguments are evaluated by the caller. Only the call itself is
    typed: a library exception is row-local nonconvergence, and a
    declared failure keeps its type.
    """

    try:
        return call()
    except (ThermoEngineOutOfDomainError, ThermoEngineNotConvergedError,
            ThermoEngineFO2UndefinedError, ThermoEngineFO2OmittedError, ThermoEngineNonFiniteField):
        raise
    except Exception as exc:
        raise ThermoEngineNotConvergedError(
            f'{type(exc).__name__}: {exc}'
        ) from exc


class PurePhaseUnknownSymbolError(ValueError):
    """The requested symbol is absent from Berman."""


class PurePhaseAccessError(RuntimeError):
    """The phase cannot be labelled on a molar basis."""


def phase_formula(phase: Any, symbol: str, *, access_error=PurePhaseAccessError) -> str:
    """Formula of a Berman phase.  Missing formula is a typed refusal.

    Falling back to the bare symbol (``Fo``) would label the molar basis
    with something that is not a formula.
    """
    formula = getattr(phase, 'formula', None)
    if callable(formula):
        formula = formula()
    if formula is None or str(formula).strip() == '':
        raise access_error(
            f'ThermoEngine phase {symbol!r} exposes no formula; refusing '
            f'to label the molar basis with the bare symbol'
        )
    return str(formula)


def _melts_quartz_correction_used(phase: Any) -> Optional[bool]:
    """Read QuartzBerman's process-wide correction flag.

    ``None`` means the flag could not be read.  Callers must not invent it.
    The getter is a zero-argument ObjC method; bool() of the unbound method
    object would be True even when the flag is off.
    """
    phase_cls = getattr(phase, '_phase_cls', None)
    if phase_cls is None:
        return None
    try:
        settings = phase_cls.quartzSettings()
        return bool(settings.isQuartzCorrectionUsed())
    except Exception:  # noqa: BLE001 - ObjC boundary; unread is not a value
        return None


_FO2_ECHO_TOLERANCE = 1.0e-3
_FO2_MONOTONIC_EPSILON = 1.0e-7
_FO2_FRACTION_WIDTH_TOLERANCE = 1.0e-10
_FE_O_MOLAR_MASS = 71.8444
_FE2_O3_MOLAR_MASS = 159.6882
_FE2O3_ROUNDOFF_WT_TOLERANCE = 1.0e-12


def _liquid_fe2o3(liquid: Mapping[str, float]) -> float:
    fe2o3_wt = float(liquid.get('Fe2O3', 0.0) or 0.0)
    if fe2o3_wt < -_FE2O3_ROUNDOFF_WT_TOLERANCE:
        raise ValueError(
            'ThermoEngine liquid Fe2O3 is physically negative beyond the '
            f'{_FE2O3_ROUNDOFF_WT_TOLERANCE:g} wt% roundoff tolerance'
        )
    return fe2o3_wt


def model_versions(model_name):
    if model_name not in _MODEL_TO_THERMOENGINE:
        known = ', '.join(sorted(_MODEL_TO_THERMOENGINE))
        raise ValueError(
            f'unknown ThermoEngine MELTS model {model_name!r}; '
            f'expected one of: {known}'
        )
    return _MODEL_TO_THERMOENGINE[model_name]


def activity_from_potentials(mu, mu0, T_K, gas_constant):
    mu_val = float(mu)
    mu0_val = float(mu0)
    T_val = float(T_K)
    if not (
        math.isfinite(mu_val)
        and math.isfinite(mu0_val)
        and math.isfinite(T_val)
    ):
        raise ValueError('chemical potentials and temperature must be finite')
    if T_val <= 0.0:
        raise ValueError('temperature must be positive')
    return math.exp((mu_val - mu0_val) / (gas_constant * T_val))


def positive_bulk(comp_wt, oxide_names):
    return {
        oxide: float(comp_wt.get(oxide, 0.0) or 0.0)
        for oxide in oxide_names
        if float(comp_wt.get(oxide, 0.0) or 0.0) > 0.0
    }


def pressure_mpa_for(pressure_bar):
    return max(float(pressure_bar) / 10.0, 1.0e-7)


class ThermoEngineSession:
    """Native state for one MELTS model."""

    _native_call = staticmethod(native_call)

    def __init__(self, model_name: str) -> None:
        self._model_name = str(model_name)
        self._melts_version, self._liq_model = model_versions(self._model_name)
        self._seed = None
        self._masses = {}
        self._thermoengine = None
        self._equilibrate = None
        self._model = None
        self._chem = None
        self._database = None
        self._liq_phase = None
        self._operation_sequence = 0
        self._operation_parent: str | None = None
        self._operation_roots: list[tuple[Any, Any]] = []

    def _molar_mass_g_per_mol(self, name):
        return self._masses[name]

    def _kress_seed(self, bulk_wt, target_fO2_log, temperature_C, pressure_bar):
        return self._seed

    def _initialize_native(self) -> None:
        import thermoengine
        from thermoengine import chem, equilibrate, model

        database = model.Database(
            database='Berman',
            liq_mod=self._liq_model,
            calib=True,
        )
        liq_phase = database.get_phase('Liq')
        # Construct once at initialization so missing Objective-C/C payloads
        # fail before the adapter advertises thermoengine mode.
        equilibrate.MELTSmodel(version=self._melts_version)

        self._thermoengine = thermoengine
        self._equilibrate = equilibrate
        self._model = model
        self._chem = chem
        self._database = database
        self._liq_phase = liq_phase

    def _pure_phase_values(
        self,
        *,
        symbol: str,
        temperature_K: float,
        pressure_bar: float,
    ) -> tuple[str, dict[str, float], Optional[bool]]:
        if self._database is None:
            raise ImportError('ThermoEngine transport not initialized')
        try:
            phase = self._database.get_phase(str(symbol))
        except Exception as exc:  # noqa: BLE001 - library boundary retype
            raise PurePhaseUnknownSymbolError(
                f'{symbol!r} is not a phase symbol in the ThermoEngine Berman '
                f'database: {exc}'
            ) from exc
        formula = phase_formula(phase, str(symbol))
        values = {}
        for field_name, method_name in (
            ('G_J_mol', 'gibbs_energy'),
            ('S_J_K_mol', 'entropy'),
            ('Cp_J_K_mol', 'heat_capacity'),
            ('H_J_mol', 'enthalpy'),
        ):
            raw = getattr(phase, method_name)(
                float(temperature_K), float(pressure_bar)
            )
            values[field_name] = self._strict_finite_float(
                raw,
                context=f'ThermoEngine {symbol} {method_name}',
            )
        correction = _melts_quartz_correction_used(phase) if str(symbol) == 'Qz' else None
        return formula, values, correction

    def _new_melts_model(self) -> Any:
        _thermoengine_native_call = self._native_call
        if self._equilibrate is None or self._operation_parent is None:
            raise ImportError('ThermoEngine operation is not initialized')
        version = self._melts_version
        melts = _thermoengine_native_call(
            lambda: self._equilibrate.MELTSmodel(version=version)
        )
        phases = melts.melts.dictionaryOfPhasesInSystem
        isolated = 0
        for phase_wrapper in phases.values():
            phase = phase_wrapper.phaseClassInstance
            try:
                phase.operationParent = self._operation_parent
            except AttributeError:
                continue
            isolated += 1
        if isolated == 0:
            raise RuntimeError(
                'ThermoEngine exposes no operationParent phase namespaces; '
                'warm reuse would carry process-global phase-instance state'
            )
        return melts

    def _track_operation_root(self, melts: Any, runs: Any) -> None:
        if runs:
            self._operation_roots.append((melts, runs[0][3]))

    def _clear_operation_palette(self) -> None:
        """Balance native global phase counters accumulated by this call."""
        for melts, root in self._operation_roots:
            phases = melts.melts.dictionaryOfPhasesInSystem
            for phase_name in melts.get_list_of_phases_in_assemblage(root):
                try:
                    phase = phases[str(phase_name)].phaseClassInstance
                    decrement = phase.decrementInstanceCountOfPhase
                except (AttributeError, KeyError):
                    continue
                decrement()
        self._operation_roots.clear()

    def _equilibrate_in_process(
        self,
        *,
        temperature_C: float,
        pressure_bar: float,
        comp_wt: Mapping[str, float],
        fO2_log: Optional[float] = None,
        warnings: tuple[str, ...] = (),
    ) -> ThermoEnginePayload:
        self._operation_sequence += 1
        self._operation_parent = (
            f'RegolithPyrolysis-{os.getpid()}-{self._operation_sequence}'
        )
        self._operation_roots = []
        try:
            return self._equilibrate_isolated(
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                comp_wt=comp_wt,
                fO2_log=fO2_log,
                warnings=warnings,
            )
        finally:
            try:
                self._clear_operation_palette()
            finally:
                self._operation_parent = None

    def _retained_solution_chemical_potentials(
        self,
        melts: Any,
        phase_name: str,
        *,
        expected_components: Mapping[str, float],
    ) -> dict[str, float]:
        """Recompute solution mu while retaining every native vector owner.

        ThermoEngine's Objective-C solution-phase implementations commonly
        take ``pointerToDouble`` from a temporary ``DoubleVector`` returned by
        ``getChemicalPotentialFromMolesOfComponents``. Under ARC that backing
        vector can be released before the pointer is copied, so the XML result
        contains allocator-history-dependent garbage. Keeping the wrappers in
        Python locals closes that lifetime hole without changing the solve.
        """
        _thermoengine_native_call = self._native_call
        state = _thermoengine_native_call(
            lambda: melts.melts.valueForKey_('equilibrateState')
        )
        phase_wrapper = _thermoengine_native_call(
            lambda: state.phasesInSystem.get(phase_name)
        )
        if phase_wrapper is None:
            phase_wrapper = next(
                (
                    wrapper for wrapper in state.phasesInSystem.values()
                    if str(wrapper.phaseClassInstance.phaseName) == phase_name
                ),
                None,
            )
        if phase_wrapper is None:
            raise ThermoEngineNotConvergedError(
                f'ThermoEngine native state lacks solution phase {phase_name!r}'
            )
        phase = phase_wrapper.phaseClassInstance
        elements_wrapper = phase_wrapper.bulkCompositionInElements
        elements_pointer = _thermoengine_native_call(
            lambda: elements_wrapper.pointerToDouble()
        )
        moles_wrapper = _thermoengine_native_call(
            lambda: phase.convertElementsToMoles_(elements_pointer)
        )
        moles_pointer = _thermoengine_native_call(
            lambda: moles_wrapper.pointerToDouble()
        )
        temperature = state.T
        pressure = state.P
        mu_wrapper = _thermoengine_native_call(
            lambda: phase.getChemicalPotentialFromMolesOfComponents_andT_andP_(
                moles_pointer, temperature, pressure,
            )
        )
        mu = _thermoengine_native_call(lambda: mu_wrapper.pointerToDouble())
        count = _thermoengine_native_call(
            lambda: phase.numberOfSolutionComponents()
        )
        components = {}
        for index in range(count):
            component = _thermoengine_native_call(
                lambda index=index: phase.componentAtIndex_(index)
            )
            components[str(component.phaseName)] = self._strict_finite_float(
                mu[index],
                context=(
                    f'ThermoEngine {phase_name} retained chemical potential'
                ),
            )
        expected = set(expected_components)
        if not expected.issubset(components):
            missing = ', '.join(sorted(expected - set(components)))
            raise ThermoEngineNotConvergedError(
                f'ThermoEngine {phase_name} native chemical potentials lack: '
                f'{missing}'
            )
        return {name: components[name] for name in expected_components}

    def _chemical_potentials_for_phase(
        self,
        melts: Any,
        root: Any,
        phase: str,
    ) -> dict[str, float]:
        _thermoengine_native_call = self._native_call
        raw_mu = _thermoengine_native_call(
            lambda: melts.get_thermo_properties_of_phase_components(
                root, phase, mode='mu'
            )
        )
        if isinstance(raw_mu, Mapping) and raw_mu and phase not in raw_mu:
            raw_mu = self._retained_solution_chemical_potentials(
                melts,
                phase,
                expected_components=raw_mu,
            )
        return self._strict_finite_mapping(
            raw_mu,
            context=f'ThermoEngine {phase} chemical potentials',
        )

    @staticmethod
    def _canonical_formula(value: Any) -> str:
        """Remove native signed-zero noise without changing formula precision."""
        return re.sub(
            r'(?<![0-9.])-0(\.0+)(?=[^0-9]|$)',
            r'0\1',
            str(value),
        )

    def _select_liquid_phase(self, phases: tuple[str, ...]) -> Optional[str]:
        for phase in phases:
            if phase.lower() == 'liquid':
                return phase
        for phase in phases:
            if phase.lower().startswith('liquid'):
                return phase
        return None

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

    def _activities_from_chemical_potentials(
        self,
        *,
        temperature_C: float,
        pressure_bar: float,
        component_mole_fraction: Mapping[str, float],
        comp_wt: Mapping[str, float],
        repair_notices: list[str] | None = None,
    ) -> dict[str, float]:
        _thermoengine_native_call = self._native_call
        liq_phase = self._liq_phase
        if liq_phase is None:
            return {}

        endmember_names = tuple(str(name) for name in liq_phase.endmember_names)
        try:
            mol = [
                float(component_mole_fraction.get(name, 0.0) or 0.0)
                for name in endmember_names
            ]
        except (TypeError, ValueError, OverflowError) as exc:
            raise ThermoEngineNotConvergedError(
                f'ThermoEngine liquid endmember fractions are invalid: {exc}'
            ) from exc
        if any(not math.isfinite(value) for value in mol):
            raise ThermoEngineNonFiniteField(
                'ThermoEngine liquid endmember fractions are not finite'
            )
        if any(value < 0.0 for value in mol):
            raise ThermoEngineNotConvergedError(
                'ThermoEngine liquid endmember fractions contain a negative value'
            )
        try:
            total = math.fsum(mol)
        except OverflowError as exc:
            raise ThermoEngineNonFiniteField(
                'ThermoEngine liquid endmember fraction total is not finite'
            ) from exc
        if not math.isfinite(total):
            raise ThermoEngineNonFiniteField(
                'ThermoEngine liquid endmember fraction total is not finite'
            )
        if total <= 0.0:
            mol = self._endmember_moles_from_wt(
                comp_wt,
                endmember_names,
                repair_notices=repair_notices,
            )
            if repair_notices is not None:
                repair_notices.append(_thermoengine_repair_notice(
                    'SR07',
                    field='component_mole_fraction',
                    item='liquid_endmember_vector',
                    action='substituted',
                    reason='empty_or_nonpositive_vector',
                    replacement='wt_derived_endmember_moles',
                ))
            if any(not math.isfinite(value) for value in mol):
                raise ThermoEngineNonFiniteField(
                    'ThermoEngine liquid endmember fractions are not finite'
                )
            try:
                total = math.fsum(mol)
            except OverflowError as exc:
                raise ThermoEngineNonFiniteField(
                    'ThermoEngine liquid endmember fraction total is not finite'
                ) from exc
            if not math.isfinite(total):
                raise ThermoEngineNonFiniteField(
                    'ThermoEngine liquid endmember fraction total is not finite'
                )
        if total <= 0.0:
            return {}
        mol = [value / total for value in mol]

        import numpy as np

        T_K = float(temperature_C) + 273.15
        P_bar = max(float(pressure_bar), 1.0e-6)
        mu_values = np.asarray(
            _thermoengine_native_call(
                lambda: liq_phase.chem_potential(T_K, P_bar, mol=[mol])
            ),
            dtype=float,
        ).reshape(-1)
        activities: dict[str, float] = {}
        for idx, name in enumerate(endmember_names):
            if idx >= len(mu_values):
                if repair_notices is not None:
                    repair_notices.append(_thermoengine_repair_notice(
                        'SR09',
                        field='chemical_potentials',
                        item=name,
                        action='omitted',
                        reason='missing_endmember_entry',
                    ))
                continue
            pure = [0.0 for _ in endmember_names]
            pure[idx] = 1.0
            mu0_values = np.asarray(
                _thermoengine_native_call(
                    lambda pure=pure: liq_phase.gibbs_energy(
                        T_K, P_bar, mol=[pure]
                    )
                ),
                dtype=float,
            ).reshape(-1)
            if len(mu0_values) == 0:
                if repair_notices is not None:
                    repair_notices.append(_thermoengine_repair_notice(
                        'SR09',
                        field='pure_state_chemical_potential',
                        item=name,
                        action='omitted',
                        reason='empty_pure_state_value',
                    ))
                continue
            try:
                # For a MELTS liquid component, mu_i - mu_i^0 = RT ln(a_i):
                # chem_potential supplies mu_i and gibbs_energy at pure i,
                # the same T and P, supplies mu_i^0. Both are J/mol and R is
                # J/(mol K), so the exponent is dimensionless. This is the
                # pure-liquid-endmember standard state. Parent-oxide identity
                # mapping belongs to
                # engines.alphamelts.domain.melts_endmember_to_parent_oxide_activity,
                # and solid measurements reach this liquid basis through
                # simulator.battery.score.fusion_comparison_reference. Keep the
                # direct engine result: its pure-SiO2 limit is 1.00003004
                # (1.3e-5 dex), also seen in the MELTS-v1 VapoRock cross-check;
                # 1e-4 dex is negligible beside the rail's 0.1-0.8 dex residuals.
                activity = self._activity_converter(
                    float(mu_values[idx]),
                    float(mu0_values[0]),
                    T_K,
                )
            except (OverflowError, ValueError):
                continue
            if activity > 0.0 and math.isfinite(activity):
                activities[name] = activity
            elif repair_notices is not None:
                repair_notices.append(_thermoengine_repair_notice(
                    'SR09',
                    field='activity',
                    item=name,
                    action='omitted',
                    reason=(
                        'nonfinite_computed_activity'
                        if not math.isfinite(activity)
                        else 'nonpositive_computed_activity'
                    ),
                ))
        return activities

    def _endmember_moles_from_wt(
        self,
        comp_wt: Mapping[str, float],
        endmember_names: tuple[str, ...],
        repair_notices: list[str] | None = None,
    ) -> list[float]:
        mol: list[float] = []
        for name in endmember_names:
            wt = float(comp_wt.get(name, 0.0) or 0.0)
            if wt <= 0.0:
                mol.append(0.0)
                if wt < 0.0 and repair_notices is not None:
                    repair_notices.append(_thermoengine_repair_notice(
                        'SR08',
                        field='liquid_composition_wt_pct',
                        item=name,
                        action='clamped',
                        reason='negative_component',
                        replacement='0.0',
                    ))
                continue
            try:
                molar_mass_g_per_mol = self._molar_mass_g_per_mol(name)
            except Exception as exc:
                raise ValueError(
                    f'ThermoEngine cannot prove molar mass for endmember {name!r}; '
                    f'refusing activity projection rather than inventing 0.0 mol'
                ) from exc
            mol.append(wt / molar_mass_g_per_mol if molar_mass_g_per_mol > 0.0 else 0.0)
        return mol

    def _fe_redox_split(self, liquid_comp: Mapping[str, float]) -> dict[str, float]:
        feo_wt = float(liquid_comp.get('FeO', 0.0) or 0.0)
        fe2o3_wt = _liquid_fe2o3(liquid_comp)
        if fe2o3_wt < 0.0:
            fe2o3_wt = 0.0
        feo_mol = self._oxide_mol('FeO', feo_wt)
        fe2o3_mol = self._oxide_mol('Fe2O3', fe2o3_wt)
        total_fe_mol = feo_mol + 2.0 * fe2o3_mol
        split = {
            'FeO_wt_pct': feo_wt,
            'Fe2O3_wt_pct': fe2o3_wt,
        }
        if total_fe_mol > 0.0:
            split['Fe3Fet_Liq'] = (2.0 * fe2o3_mol) / total_fe_mol
        return split

    def _oxide_mol(self, oxide: str, wt: float) -> float:
        if wt <= 0.0:
            return 0.0
        try:
            molar_mass_g_per_mol = self._molar_mass_g_per_mol(oxide)
        except Exception as exc:
            raise ValueError(
                f'ThermoEngine cannot prove molar mass for oxide {oxide!r}; '
                f'refusing measured-looking 0.0 mol for positive wt%'
            ) from exc
        return wt / molar_mass_g_per_mol if molar_mass_g_per_mol > 0.0 else 0.0

    def _solve_imposed_fO2(
        self,
        *,
        temperature_C: float,
        pressure_bar: float,
        pressure_mpa: float,
        bulk_wt: Mapping[str, float],
        target_fO2_log: float,
        repair_notices: list[str] | None = None,
    ) -> tuple[Any, Any, float, int]:
        _thermoengine_native_call = self._native_call
        if not math.isfinite(target_fO2_log):
            raise ThermoEngineOutOfDomainError(
                ThermoEngineRefusalCause.FO2_TARGET_NOT_FINITE,
            )
        feo_moles = float(bulk_wt.get('FeO', 0.0) or 0.0) / _FE_O_MOLAR_MASS
        fe2o3_moles = (
            float(bulk_wt.get('Fe2O3', 0.0) or 0.0) / _FE2_O3_MOLAR_MASS
        )
        total_fe_moles = feo_moles + 2.0 * fe2o3_moles
        if total_fe_moles <= 0.0:
            raise ThermoEngineOutOfDomainError(
                ThermoEngineRefusalCause.FO2_REQUIRES_IRON,
            )
        initial_fraction = self._kress_seed(
            bulk_wt, target_fO2_log, temperature_C, pressure_bar,
        )
        if not math.isfinite(initial_fraction) or not 0.0 < initial_fraction < 1.0:
            raise ThermoEngineOutOfDomainError(
                ThermoEngineRefusalCause.FO2_SEED_NOT_INTERIOR,
                requested=target_fO2_log,
            )
        solve_count = 0

        def evaluate(ferric_fraction: float) -> tuple[Any, Any, float]:
            nonlocal solve_count
            candidate = dict(bulk_wt)
            candidate['Fe2O3'] = (
                total_fe_moles * ferric_fraction / 2.0 * _FE2_O3_MOLAR_MASS
            )
            candidate['FeO'] = (
                total_fe_moles * (1.0 - ferric_fraction) * _FE_O_MOLAR_MASS
            )
            model = self._new_melts_model()
            _thermoengine_native_call(
                lambda: model.set_bulk_composition(candidate)
            )
            result = _thermoengine_native_call(
                lambda: model.equilibrate_tp(
                    temperature_C,
                    pressure_mpa,
                    initialize=True,
                )
            )
            self._track_operation_root(model, result)
            solve_count += 1
            if not result:
                raise ThermoEngineNotConvergedError(
                    'ThermoEngine returned no equilibration result'
                )
            status, _T_C, _P_MPa, root = result[0]
            if 'success' not in str(status).lower():
                raise ThermoEngineNotConvergedError(
                    f'ThermoEngine equilibrium status: {status}'
                )
            solved = self._echo_log_fO2(
                model,
                root,
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                repair_notices=repair_notices,
            )
            return model, result, solved

        def require_unique(
            point: tuple[float, float, Any, Any],
            lower: tuple[float, float, Any, Any] | None,
            upper: tuple[float, float, Any, Any] | None,
        ) -> tuple[Any, Any, float, int]:
            probes = [point]
            for bound in (lower, upper):
                if bound is None:
                    continue
                distance = abs(point[0] - bound[0])
                direction = -1.0 if bound[0] < point[0] else 1.0
                for scale in (0.5, 0.1, 0.01, 0.001):
                    probe_fraction = point[0] + direction * distance * scale
                    if abs(probe_fraction - point[0]) <= (
                        _FO2_FRACTION_WIDTH_TOLERANCE
                    ):
                        continue
                    probe_model, probe_result, probe_solved = evaluate(
                        probe_fraction)
                    probes.append((
                        probe_fraction,
                        probe_solved,
                        probe_model,
                        probe_result,
                    ))
            self._validate_fO2_order(probes)
            return point[2], point[3], point[1], solve_count

        initial_model, initial_result, initial_solved = evaluate(initial_fraction)
        initial_point = (
            initial_fraction,
            initial_solved,
            initial_model,
            initial_result,
        )
        sampled = [initial_point]
        local_fractions = (
            max(1.0e-8, 0.5 * initial_fraction),
            min(
                0.99999999,
                initial_fraction + 0.1 * (1.0 - initial_fraction),
            ),
        )
        for sample_fraction in local_fractions:
            if any(
                abs(sample_fraction - point[0])
                <= _FO2_FRACTION_WIDTH_TOLERANCE
                for point in sampled
            ):
                continue
            sample_model, sample_result, sample_solved = evaluate(sample_fraction)
            sampled.append((
                sample_fraction,
                sample_solved,
                sample_model,
                sample_result,
            ))
        sampled.sort(key=lambda item: item[0])
        self._validate_fO2_order(sampled)
        if abs(initial_solved - target_fO2_log) < _FO2_ECHO_TOLERANCE:
            initial_index = sampled.index(initial_point)
            return require_unique(
                initial_point,
                sampled[initial_index - 1] if initial_index > 0 else None,
                (
                    sampled[initial_index + 1]
                    if initial_index + 1 < len(sampled)
                    else None
                ),
            )
        expansion_fractions = (
            (
                0.1 * initial_fraction,
                0.01 * initial_fraction,
                1.0e-8,
            )
            if target_fO2_log < initial_solved
            else (
                initial_fraction + 0.5 * (1.0 - initial_fraction),
                initial_fraction + 0.9 * (1.0 - initial_fraction),
                initial_fraction + 0.99 * (1.0 - initial_fraction),
                0.99999999,
            )
        )
        for sample_fraction in expansion_fractions:
            if sampled[0][1] <= target_fO2_log <= sampled[-1][1]:
                break
            if any(
                abs(sample_fraction - point[0])
                <= _FO2_FRACTION_WIDTH_TOLERANCE
                for point in sampled
            ):
                continue
            sample_model, sample_result, sample_solved = evaluate(sample_fraction)
            sampled.append((
                sample_fraction,
                sample_solved,
                sample_model,
                sample_result,
            ))
            sampled.sort(key=lambda item: item[0])
            self._validate_fO2_order(sampled)
        if not sampled[0][1] <= target_fO2_log <= sampled[-1][1]:
            raise ThermoEngineOutOfDomainError(
                ThermoEngineRefusalCause.FO2_OUTSIDE_ATTAINABLE_BRACKET,
                requested=target_fO2_log,
            )
        for index, point in enumerate(sampled):
            if abs(point[1] - target_fO2_log) < _FO2_ECHO_TOLERANCE:
                return require_unique(
                    point,
                    sampled[index - 1] if index > 0 else None,
                    sampled[index + 1] if index + 1 < len(sampled) else None,
                )
        left, right = next(
            (lower, upper)
            for lower, upper in zip(sampled, sampled[1:])
            if lower[1] <= target_fO2_log <= upper[1]
        )

        for _iteration in range(48):
            echo_width = right[1] - left[1]
            if echo_width <= 2.0 * _FO2_ECHO_TOLERANCE:
                closest = min(
                    (left, right),
                    key=lambda item: abs(item[1] - target_fO2_log),
                )
                if abs(closest[1] - target_fO2_log) < _FO2_ECHO_TOLERANCE:
                    return closest[2], closest[3], closest[1], solve_count
                break
            if right[0] - left[0] <= _FO2_FRACTION_WIDTH_TOLERANCE:
                raise ThermoEngineOutOfDomainError(
                    ThermoEngineRefusalCause.FO2_BRACKET_COLLAPSED,
                    requested=target_fO2_log,
                )
            fraction = 0.5 * (left[0] + right[0])
            model, result, solved = evaluate(fraction)
            point = (fraction, solved, model, result)
            self._validate_fO2_order((left, point, right))
            if abs(solved - target_fO2_log) < _FO2_ECHO_TOLERANCE:
                return require_unique(point, left, right)
            if solved < target_fO2_log:
                left = point
            else:
                right = point
        nearest = min(
            (left, right),
            key=lambda item: abs(item[1] - target_fO2_log),
        )
        raise ThermoEngineOutOfDomainError(
            ThermoEngineRefusalCause.FO2_IMPOSE_OUTSIDE_TOLERANCE,
            requested=target_fO2_log,
            solved=nearest[1],
        )

    @staticmethod
    def _validate_fO2_order(points: Any) -> None:
        ordered = sorted(points, key=lambda item: item[0])
        for lower, upper in zip(ordered, ordered[1:]):
            delta = float(upper[1]) - float(lower[1])
            if delta <= _FO2_MONOTONIC_EPSILON:
                raise ThermoEngineOutOfDomainError(
                    ThermoEngineRefusalCause.FO2_NONMONOTONIC_BUFFERED,
                    requested=float(lower[1]),
                    solved=float(upper[1]),
                )

    def _echo_log_fO2(
        self,
        melts: Any,
        root: Any,
        *,
        temperature_C: float,
        pressure_bar: float,
        repair_notices: list[str] | None = None,
    ) -> float:
        _thermoengine_native_call = self._native_call
        if self._database is None or self._chem is None:
            raise ImportError('ThermoEngine redox model not initialized')
        phases = tuple(
            str(name) for name in _thermoengine_native_call(
                lambda: melts.get_list_of_phases_in_assemblage(root)
            )
        )
        liquid_phase = self._select_liquid_phase(phases)
        if liquid_phase is None:
            raise ThermoEngineOutOfDomainError(
                ThermoEngineRefusalCause.FO2_ECHO_REQUIRES_LIQUID,
            )
        liquid = self._finite_mapping(
            _thermoengine_native_call(
                lambda: melts.get_composition_of_phase(
                    root, liquid_phase, 'oxide_wt'
                )
            ),
            source=f'{liquid_phase}.oxide_wt',
            repair_notices=repair_notices,
        )
        liquid_fe2o3 = _liquid_fe2o3(liquid)
        if liquid_fe2o3 < 0.0:
            # MELTS normalization can leave ~1e-14 wt% negative Fe2O3.  A
            # 1e-12 wt% tolerance is two orders larger than that observed
            # residue yet eleven orders below a 0.1 wt% reportable oxide.
            # Clamp only to the physical zero-ferric boundary; never invent a
            # positive ferric inventory to make Kress91 logarithms finite.
            liquid['Fe2O3'] = 0.0
            liquid_fe2o3 = 0.0
        if liquid_fe2o3 == 0.0:
            raise ThermoEngineFO2UndefinedError(
                'ThermoEngine liquid Fe2O3 is at the zero-ferric limiting '
                'state; finite Kress91 fO2 echo is undefined'
            )
        import numpy as np

        wt = np.array([
            float(liquid.get(str(oxide), 0.0) or 0.0)
            for oxide in self._chem.OXIDE_ORDER
        ])
        mol = _thermoengine_native_call(
            lambda: self._chem.wt_to_mol_oxide(wt)
        )
        redox = _thermoengine_native_call(
            lambda: self._database.redox_state(
                np.array([temperature_C + 273.15]),
                np.array([pressure_bar]),
                oxide_comp={'Liq': mol},
                phase_of_interest='Liq',
                method='Kress91',
            )
        )
        solved = float(np.asarray(redox).reshape(-1)[0])
        if not math.isfinite(solved):
            raise ThermoEngineOutOfDomainError(
                ThermoEngineRefusalCause.FO2_ECHO_NONFINITE,
            )
        return solved

    def _equilibrate_isolated(
        self,
        *,
        temperature_C: float,
        pressure_bar: float,
        comp_wt: Mapping[str, float],
        fO2_log: Optional[float] = None,
        warnings: tuple[str, ...] = (),
    ) -> ThermoEnginePayload:
        _thermoengine_native_call = self._native_call
        if self._equilibrate is None or self._liq_phase is None:
            raise ImportError('ThermoEngine transport not initialized')

        melts = self._new_melts_model()
        oxide_names = tuple(
            str(name) for name in _thermoengine_native_call(
                lambda: melts.get_oxide_names()
            )
        )
        bulk_wt = positive_bulk(comp_wt, oxide_names)
        if not bulk_wt:
            raise ValueError('ThermoEngine composition has no MELTS oxides')

        pressure_mpa = pressure_mpa_for(pressure_bar)
        pressure_bar = pressure_mpa * 10.0
        solved_fO2_log: Optional[float] = None
        solved_fO2_reason: Optional[str] = None
        fO2_solve_count = 1
        repair_notices: list[str] = []
        if fO2_log is None:
            _thermoengine_native_call(
                lambda: melts.set_bulk_composition(bulk_wt)
            )
            runs = _thermoengine_native_call(
                lambda: melts.equilibrate_tp(
                    float(temperature_C),
                    pressure_mpa,
                    initialize=True,
                )
            )
            self._track_operation_root(melts, runs)
        else:
            melts, runs, solved_fO2_log, fO2_solve_count = self._solve_imposed_fO2(
                temperature_C=float(temperature_C),
                pressure_bar=float(pressure_bar),
                pressure_mpa=pressure_mpa,
                bulk_wt=bulk_wt,
                target_fO2_log=float(fO2_log),
                repair_notices=repair_notices,
            )
        if not runs:
            return ThermoEnginePayload(
                warnings=tuple(warnings) + (
                    'ThermoEngine returned no equilibration result',
                ),
            )

        status, _T_C, _P_MPa, root = runs[0]
        status_text = str(status)
        if 'success' not in status_text.lower():
            return ThermoEnginePayload(
                warnings=tuple(warnings) + (
                    f'ThermoEngine equilibrium status: {status_text}',
                ),
            )

        phases = tuple(
            str(phase) for phase in _thermoengine_native_call(
                lambda: melts.get_list_of_phases_in_assemblage(root)
            )
        )
        if fO2_log is None and self._select_liquid_phase(phases) is not None:
            try:
                solved_fO2_log = self._echo_log_fO2(
                    melts,
                    root,
                    temperature_C=float(temperature_C),
                    pressure_bar=float(pressure_bar),
                    repair_notices=repair_notices,
                )
            except ThermoEngineFO2UndefinedError:
                solved_fO2_reason = 'undefined_zero_ferric_liquid'
        phase_masses_kg = {}
        for phase in phases:
            mass_g = float(_thermoengine_native_call(
                lambda phase=phase: melts.get_mass_of_phase(root, phase)
            ))
            if mass_g > 0.0:
                phase_masses_kg[phase] = mass_g / 1000.0
        total_mass_kg = sum(phase_masses_kg.values())
        liquid_phase = self._select_liquid_phase(phases)
        liquid_mass_kg = phase_masses_kg.get(liquid_phase or '', 0.0)
        liquid_fraction = (
            max(0.0, min(1.0, liquid_mass_kg / total_mass_kg))
            if total_mass_kg > 0.0 else 0.0
        )
        phase_compositions = {
            phase: self._strict_finite_mapping(
                _thermoengine_native_call(
                    lambda phase=phase: melts.get_composition_of_phase(
                        root, phase, 'oxide_wt'
                    )
                ),
                context=f'ThermoEngine {phase} phase composition',
            )
            for phase in phases
        }
        property_names = {
            'gibbs_free_energy_J': 'GibbsFreeEnergy',
            'enthalpy_J': 'Enthalpy',
            'entropy_J_K': 'Entropy',
            'volume_m3': 'Volume',
            'heat_capacity_J_K': 'HeatCapacity',
            'density_kg_m3': 'Density',
            'dVdP_m3_bar': 'DvDp',
            'dVdT_m3_K': 'DvDt',
        }
        phase_thermo: dict[str, dict[str, Any]] = {}
        for phase in phases:
            values = {
                name: self._strict_finite_float(
                    _thermoengine_native_call(
                        lambda phase=phase, property_name=property_name: (
                            melts.get_property_of_phase(
                                root, phase, property_name
                            )
                        )
                    ),
                    context=f'ThermoEngine {phase} {property_name}',
                )
                for name, property_name in property_names.items()
            }
            # ThermoEngine documents phase Volume in J/bar. Since
            # 1 J / 1 bar = 1e-5 m3, convert here; alphaMELTS table volumes
            # take their separate cm3 -> m3 path before both engines emit the
            # same ``volume_m3`` key.
            values['volume_m3'] *= 1.0e-5
            # ThermoEngine exposes Volume in J/bar, DvDp in J/bar^2,
            # and DvDt in J/(bar K). Since 1 J/bar = 1e-5 m3, the same
            # conversion produces m3/bar and m3/K derivatives.
            values['dVdP_m3_bar'] *= 1.0e-5
            values['dVdT_m3_K'] *= 1.0e-5
            values['density_kg_m3'] *= 1000.0
            values['reference_mass_kg'] = phase_masses_kg[phase]
            values['reference_basis'] = 'thermoengine_solver_phase_amount'
            phase_thermo[phase] = values
        chem_potentials: dict[str, dict[str, Any]] = {}
        for phase in phases:
            raw_mu = self._chemical_potentials_for_phase(melts, root, phase)
            components = dict(raw_mu)
            source_basis = 'chemical_potential_J_mol'
            conversion: dict[str, Any] = {}
            if len(raw_mu) == 1 and phase in raw_mu:
                formula_payload = _thermoengine_native_call(
                    lambda phase=phase: melts.get_composition_of_phase(
                        root, phase, 'component'
                    )
                )
                formula = str(dict(formula_payload or {}).get('formula') or '')
                if not formula:
                    raise ValueError(
                        f'ThermoEngine pure phase {phase!r} lacks a formula '
                        'needed to convert specific Gibbs energy to J/mol'
                    )
                source_basis = 'specific_gibbs_energy_J_g'
                conversion = {'formula': formula}
            chem_potentials[phase] = {
                'basis': 'chemical_potential',
                'units': 'J/g' if conversion else 'J/mol',
                'source_basis': source_basis,
                'components': components,
                **conversion,
            }
        raw_affinities = _thermoengine_native_call(
            lambda: melts.get_dictionary_of_affinities(root, sort=False)
        )
        if not isinstance(raw_affinities, Mapping):
            raise ValueError(
                'ThermoEngine phase affinities must be a mapping; '
                f'got {type(raw_affinities).__name__}'
            )
        phase_affinities: dict[str, dict[str, Any]] = {}
        for phase, raw_value in raw_affinities.items():
            if not isinstance(raw_value, (list, tuple)) or len(raw_value) != 2:
                raise ValueError(
                    f'ThermoEngine phase affinity {phase!r} must be '
                    f'(affinity, composition); got {raw_value!r}'
                )
            affinity, composition = raw_value
            affinity_value = self._strict_finite_float(
                affinity,
                context=f'ThermoEngine {phase} phase affinity',
            )
            sentinel = affinity_value == 999999.0
            phase_affinities[str(phase)] = {
                # get_dictionary_of_affinities contains phases absent from the
                # assemblage and rewrites a native zero affinity to 999999.
                # Restore that zero and label its state; never expose the
                # sentinel as a physical delta-G value. The companion string is
                # a phase formula, not mole fractions.
                'affinity_J': 0.0 if sentinel else affinity_value,
                'state': 'zero_affinity_sentinel' if sentinel else 'undersaturated',
                'phase_scope': 'not_in_equilibrium_assemblage',
                'composition_formula': self._canonical_formula(composition),
            }
        system_enthalpy = sum(
            float(values['enthalpy_J']) for values in phase_thermo.values()
        )
        system_entropy = sum(
            float(values['entropy_J_K']) for values in phase_thermo.values()
        )
        system_volume = sum(
            float(values['volume_m3']) for values in phase_thermo.values()
        )
        system_heat_capacity = sum(
            float(values['heat_capacity_J_K'])
            for values in phase_thermo.values()
        )
        system_dVdP = sum(
            float(values['dVdP_m3_bar']) for values in phase_thermo.values()
        )
        system_dVdT = sum(
            float(values['dVdT_m3_K']) for values in phase_thermo.values()
        )
        thermodynamic_basis = {
            'reference_basis': 'thermoengine_solver_system_amount',
            'reference_mass_kg': total_mass_kg,
            'system_enthalpy': {'units': 'J'},
            'system_entropy': {'units': 'J/K'},
            'system_volume': {'units': 'm3', 'source_units': 'J/bar'},
            'system_heat_capacity_Cp': {'units': 'J/K'},
            'system_dVdP_m3_bar': {'units': 'm3/bar'},
            'system_dVdT_m3_K': {'units': 'm3/K'},
        }
        # Autoreview r4 P2 (2026-05-27): only emit a liquid composition
        # / activities / Fe-redox split when ThermoEngine actually
        # reports a liquid phase.  The prior code fell back to the
        # bulk-oxide composition whenever ``liquid_comp`` was empty,
        # which (a) fabricated a liquid composition for subsolidus or
        # fully crystallized assemblages, then (b) derived activities
        # and Fe redox from that fabrication, breaking the
        # liquid_fraction-driven freeze-gate diagnostic (callers could
        # not distinguish a real liquid from a fabricated one).  Now
        # the bulk-fallback only fires when a liquid phase IS reported
        # but the composition API returned an incomplete payload, and
        # the situation surfaces as a warning so it is auditable.
        extra_warnings: list[str] = []
        if liquid_phase:
            liquid_comp = self._finite_mapping(
                _thermoengine_native_call(
                    lambda: melts.get_composition_of_phase(
                        root, liquid_phase, 'oxide_wt'
                    )
                ),
                source=f'{liquid_phase}.oxide_wt',
                repair_notices=repair_notices,
            )
            if not liquid_comp:
                liquid_comp = dict(bulk_wt)
                extra_warnings.extend((
                    'ThermoEngine reported liquid phase '
                    f'{liquid_phase!r} but composition_of_phase returned '
                    'an empty payload; falling back to bulk composition.',
                    _thermoengine_repair_notice(
                        'SR06',
                        field='liquid_composition_wt_pct',
                        item=liquid_phase,
                        action='substituted',
                        reason='empty_reported_liquid_composition',
                        replacement='bulk_composition',
                    ),
                ))
            # Preserve the component payload unchanged so the activity adapter
            # retains its existing failure classification for invalid values.
            liquid_components = dict(
                _thermoengine_native_call(
                    lambda: melts.get_composition_of_phase(
                        root, liquid_phase, 'component'
                    )
                )
                or {}
            )
        else:
            # No liquid phase: leave composition + activities + Fe redox
            # empty.  Subsolidus / fully crystallized states surface as
            # ``liquid_fraction=0`` with an empty ``liquid_composition_wt_pct``,
            # which is exactly what downstream consumers (freeze-gate,
            # evaporation flux gate) need to refuse evaporation cleanly.
            liquid_comp = {}
            liquid_components = {}

        if liquid_phase and liquid_comp:
            activities = self._activities_from_chemical_potentials(
                temperature_C=float(temperature_C),
                pressure_bar=float(pressure_bar),
                component_mole_fraction=liquid_components,
                comp_wt=liquid_comp,
                repair_notices=repair_notices,
            )
            fe_redox_split = self._fe_redox_split(liquid_comp)
        else:
            activities = {}
            fe_redox_split = {}

        return ThermoEnginePayload(
            phases_present=phases,
            phase_masses_kg=phase_masses_kg,
            phase_compositions=phase_compositions,
            phase_thermo=phase_thermo,
            chem_potentials=chem_potentials,
            phase_affinities=phase_affinities,
            thermodynamic_basis=thermodynamic_basis,
            liquid_density_kg_m3=(
                None
                if liquid_phase is None
                else float(phase_thermo[liquid_phase]['density_kg_m3'])
            ),
            system_enthalpy=system_enthalpy,
            system_entropy=system_entropy,
            system_volume=system_volume,
            system_heat_capacity_Cp=system_heat_capacity,
            system_dVdP_m3_bar=system_dVdP,
            system_dVdT_m3_K=system_dVdT,
            liquid_fraction=liquid_fraction,
            liquid_composition_wt_pct=liquid_comp,
            activity_coefficients=activities,
            fe_redox_split=fe_redox_split,
            solved_fO2_log=solved_fO2_log,
            solved_fO2_reason=solved_fO2_reason,
            phase_universe_size=len(_thermoengine_native_call(
                lambda: melts.get_phase_names()
            )),
            fO2_solve_count=fO2_solve_count,
            solver_status=status_text,
            solver_converged=True,
            # MELTSmodel returns convergence status but exposes no iteration
            # count in its public result or XML tree.
            solver_iterations=None,
            warnings=tuple(warnings) + tuple(dict.fromkeys(repair_notices)) + tuple(extra_warnings) + (
                f'ThermoEngine status: {status_text}',
            ),
        )


def _register_worker_fault_handler(
    error_log_path: str | os.PathLike[str],
    diagnostic_signal: int,
) -> Any:
    path = Path(error_log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    errlog = path.open('a', encoding='utf-8', buffering=1)
    try:
        faulthandler.register(
            diagnostic_signal,
            file=errlog,
            all_threads=True,
        )
    except BaseException:
        errlog.close()
        raise
    return errlog


def _append_solve_input_line(
    errlog: Any,
    *,
    worker_id: int,
    temperature_C: float,
    pressure_bar: float,
    comp_wt: Mapping[str, float],
    fO2_log: Optional[float],
) -> None:
    normalized_comp = {
        str(oxide): float(value)
        for oxide, value in sorted(comp_wt.items())
    }
    encoded_comp = json.dumps(
        normalized_comp,
        sort_keys=True,
        separators=(',', ':'),
    ).encode('utf-8')
    comp_hash = hashlib.sha256(encoded_comp).hexdigest()[:16]
    timestamp = datetime.now(timezone.utc).isoformat(
        timespec='milliseconds').replace('+00:00', 'Z')
    fO2_value = 'intrinsic' if fO2_log is None else f'{float(fO2_log):g}'
    errlog.write(
        f'worker_id={worker_id} | comp_sha256={comp_hash} | '
        f'T_C={float(temperature_C):g} | P_bar={float(pressure_bar):g} | '
        f'fO2_log={fO2_value} | timestamp={timestamp}\n'
    )
    errlog.flush()


def start(*, model_name, smoke=False, registry=None, diagnostic_log_path=None,
          watchdog_grace_s=0., **options):
    from ._python import start_python

    return start_python(
        'thermoengine', 'ThermoEngine', [model_name, str(int(smoke))],
        registry=registry, diagnostic_log_path=diagnostic_log_path,
        watchdog_grace_s=watchdog_grace_s, **options,
    )


def _number(value, *, tagged=False):
    from openvapour.runner.failures import ProtocolError

    if tagged and isinstance(value, dict) and set(value) == {'nonfinite'}:
        return float(value['nonfinite'])
    if type(value) not in (int, float):
        raise ProtocolError('expected numeric ThermoEngine input')
    return value


def _handle(session, request, errlog):
    from openvapour.runner.failures import ProtocolError

    kind = request.get('request_kind')
    if kind == 'inputs':
        return dict(oxides=list(map(str, session._chem.OXIDE_ORDER)),
                    endmembers=list(map(str, session._liq_phase.endmember_names)))
    if kind == 'pure_phase':
        formula, values, correction = session._pure_phase_values(
            symbol=request['symbol'], temperature_K=_number(request['temperature_K']),
            pressure_bar=_number(request['pressure_bar']),
        )
        return dict(formula=formula, values=values, correction=correction)
    if kind is not None:
        raise ProtocolError('unknown ThermoEngine request')
    session._masses = {k: _number(v) for k, v in request.pop('masses').items()}
    seed = request.pop('seed')
    session._seed = None if seed is None else _number(seed, tagged=True)
    for key in ('temperature_C', 'pressure_bar', 'fO2_log'):
        if key != 'fO2_log' or request[key] is not None:
            request[key] = _number(request[key], tagged=key == 'fO2_log')
    request['comp_wt'] = {k: _number(v, tagged=True) for k, v in request['comp_wt'].items()}
    warnings = tuple(request.pop('warnings', ()))
    if errlog is not None:
        _append_solve_input_line(errlog, worker_id=os.getpid(), **request)
    payload = session._equilibrate_in_process(**request, warnings=warnings)
    return {key: _encode_numbers(value) for key, value in vars(payload).items()}


def _encode_numbers(value):
    from openvapour.runner.messages import evidence_number

    if isinstance(value, dict):
        return {k: _encode_numbers(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_encode_numbers(v) for v in value]
    return evidence_number(value) if isinstance(value, float) else value


def _bootstrap():
    import sys
    import signal
    from openvapour.install.verify import identity
    from openvapour.runner.messages import ready

    exe = Path(sys.executable)
    loaded = identity('thermoengine', exe.parents[2], exe)
    session = ThermoEngineSession(sys.argv[1])
    session._initialize_native()
    errlog = _register_worker_fault_handler(sys.argv[3], signal.SIGUSR1) if sys.argv[3] else None
    smoke = sys.argv[2] == '1'

    def handle(request):
        try:
            if 'gas_constant' in request:
                gas_constant = _number(request.pop('gas_constant'))
                session._activity_converter = (
                    lambda mu, mu0, temperature: 1.0 if smoke else
                    activity_from_potentials(mu, mu0, temperature, gas_constant)
                )
            return _handle(session, request, errlog)
        except Exception as exc:
            cause = getattr(exc, 'cause', None)
            exc.evidence = _encode_numbers(getattr(exc, 'evidence', []))
            exc.details = _encode_numbers(dict(
                cause=cause.value if isinstance(cause, ThermoEngineRefusalCause) else None,
                status=getattr(exc, 'backend_failure_category', None),
                requested=getattr(exc, 'requested', None), solved=getattr(exc, 'solved', None),
                notes=getattr(exc, '__notes__', []),
            ))
            raise

    return ready(*loaded), handle


if __name__ == '__main__':
    from openvapour.runner.process import serve

    faulthandler.enable()
    serve(_bootstrap)
