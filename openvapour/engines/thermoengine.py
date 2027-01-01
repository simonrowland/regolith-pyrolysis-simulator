"""Native ThermoEngine MELTS session and solve results."""

from __future__ import annotations

import math
import os
import re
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


_MODEL_TO_THERMOENGINE = {
    'MELTSv1.0.2': ('1.0.2', 'v1.0'),
    'MELTSv1.1.0': ('1.1.0', 'v1.1'),
    'MELTSv1.2.0': ('1.2.0', 'v1.2'),
    'pMELTS': ('5.6.1', 'pMELTS'),
}


def native_call(declared_failures, call):
    """Run one bound ThermoEngine/ENKI call.

    Arguments are evaluated by the caller. Only the call itself is
    typed: a library exception is row-local nonconvergence, and a
    declared failure keeps its type.
    """

    try:
        return call()
    except declared_failures:
        raise
    except Exception as exc:
        raise ThermoEngineNotConvergedError(
            f'{type(exc).__name__}: {exc}'
        ) from exc


def phase_formula(access_error, phase: Any, symbol: str) -> str:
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


class ThermoEngineSession:
    """Native state for one MELTS model."""

    def __init__(self, model_name: str) -> None:
        self._model_name = str(model_name)
        if self._model_name not in _MODEL_TO_THERMOENGINE:
            known = ', '.join(sorted(_MODEL_TO_THERMOENGINE))
            raise ValueError(
                f'unknown ThermoEngine MELTS model {self._model_name!r}; '
                f'expected one of: {known}'
            )
        self._thermoengine = None
        self._equilibrate = None
        self._model = None
        self._chem = None
        self._database = None
        self._liq_phase = None
        self._melts_version = '1.0.2'
        self._liq_model = 'v1.0'
        self._operation_sequence = 0
        self._operation_parent: str | None = None
        self._operation_roots: list[tuple[Any, Any]] = []

    def _initialize_native(self) -> None:
        import thermoengine
        from thermoengine import chem, equilibrate, model

        melts_version, liq_model = _MODEL_TO_THERMOENGINE[self._model_name]
        database = model.Database(
            database='Berman',
            liq_mod=liq_model,
            calib=True,
        )
        liq_phase = database.get_phase('Liq')
        # Construct once at initialization so missing Objective-C/C payloads
        # fail before the adapter advertises thermoengine mode.
        equilibrate.MELTSmodel(version=melts_version)

        self._thermoengine = thermoengine
        self._equilibrate = equilibrate
        self._model = model
        self._chem = chem
        self._database = database
        self._liq_phase = liq_phase
        self._melts_version = melts_version
        self._liq_model = liq_model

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
            raise self._unknown_symbol_error(
                f'{symbol!r} is not a phase symbol in the ThermoEngine Berman '
                f'database: {exc}'
            ) from exc
        formula = self._phase_formula(phase, str(symbol))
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
