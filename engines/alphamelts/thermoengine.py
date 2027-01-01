"""ThermoEngine transport for the AlphaMELTS provider.

This module is a transport selector only.  ThermoEngine stays behind the
existing :class:`AlphaMELTSProvider`; it does not own an intent and it never
emits a ledger transition.
"""

from __future__ import annotations

import math
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from openvapour.engines import thermoengine as native
from openvapour.runner.failures import NativeError, ProtocolError
from openvapour.runner.messages import evidence_number
from openvapour.engines.thermoengine import (
    REASON_BY_REFUSAL_CAUSE as REASON_BY_REFUSAL_CAUSE,
    STATUS_BY_REFUSAL_CAUSE,
    ThermoEngineFO2UndefinedError,
    ThermoEngineNonFiniteField,
    ThermoEngineNotConvergedError,
    ThermoEngineOutOfDomainError,
    ThermoEnginePayload,
    ThermoEngineRefusalCause,
    ThermoEngineFO2OmittedError,
    refusal_reason as refusal_reason,
    _FO2_ECHO_TOLERANCE,
)
from simulator.accounting.formulas import resolve_species_formula
from simulator.engine_local_config import (
    cache_version_for,
    warn_legacy_once,
)
from simulator.engine_pool import (
    EngineWorkerRemoteError,
    EngineWorkerTimeout,
)
from simulator.melt_backend.runner_worker import RunnerWorker
from simulator.physical_constants import GAS_CONSTANT
from simulator.accounting.exceptions import AccountingError
from engines.alphamelts.petthermo import (
    _PetThermoToolsExternalCallFailure,
    _PetThermoToolsUnavailable,
)
from simulator.melt_backend.pure_phase import (
    GIBBS_CONVENTION_APPARENT_298,
    PurePhaseAccessError,
    PurePhaseProperties,
    PurePhaseUnknownSymbolError,
)


ActivityConverter = Callable[[float, float, float], float]


class ThermoEngineIsolationError(RuntimeError):
    """Refusal to run native ThermoEngine outside its killable worker."""

    backend_failure_category = 'refused'
    backend_status_reason = 'thermoengine_isolation_required'
    backend_failure_reason_code = backend_status_reason


class ThermoEngineTimeoutCause(str, Enum):
    """Closed set of ThermoEngine unfinished-computation causes.

    A timeout is not absence, not a policy refusal, and not an
    out-of-domain result. Status is derived from the token. No
    default branch: an unclassified cause raises. The engine-absence
    token is import-time forbidden.
    """

    SMOKE_EQUILIBRIUM_TIMEOUT = 'smoke_equilibrium_timeout'
    WARM_CALL_EQUILIBRIUM_TIMEOUT = 'warm_call_equilibrium_timeout'


REASON_BY_TIMEOUT_CAUSE: Mapping[ThermoEngineTimeoutCause, str] = {
    ThermoEngineTimeoutCause.SMOKE_EQUILIBRIUM_TIMEOUT: (
        'ThermoEngine smoke equilibrium timed out'
    ),
    ThermoEngineTimeoutCause.WARM_CALL_EQUILIBRIUM_TIMEOUT: (
        'ThermoEngine warm-call equilibrium timed out'
    ),
}

# Kernel status derived from the token. A timeout is unfinished
# computation: the engine was invoked and the deadline expired
# before a result. IntentResult vocabulary (dto.py) is ok / refused
# / not_converged / out_of_domain / unavailable / unsupported.
# refused is a policy gate; unavailable is engine-absent;
# out_of_domain is computed-unattainable; not_converged is the
# existing unfinished-computation token. silent_zero's three
# categories (missing input / out-of-domain / proven zero) do not
# cover a wall-clock miss. Do not add a fourth kernel status.
STATUS_BY_TIMEOUT_CAUSE: Mapping[ThermoEngineTimeoutCause, str] = {
    ThermoEngineTimeoutCause.SMOKE_EQUILIBRIUM_TIMEOUT: 'not_converged',
    ThermoEngineTimeoutCause.WARM_CALL_EQUILIBRIUM_TIMEOUT: 'not_converged',
}

_ALLOWED_TIMEOUT_STATUSES = frozenset({'not_converged'})
_SMOKE_TIMEOUT_MARK = 'smoke equilibrium timed out'
_WARM_CALL_TIMEOUT_MARK = 'warm-call equilibrium timed out'
_TIMEOUT_MARKS: tuple[tuple[str, ThermoEngineTimeoutCause], ...] = (
    (_SMOKE_TIMEOUT_MARK, ThermoEngineTimeoutCause.SMOKE_EQUILIBRIUM_TIMEOUT),
    (_WARM_CALL_TIMEOUT_MARK, ThermoEngineTimeoutCause.WARM_CALL_EQUILIBRIUM_TIMEOUT),
)

if set(REASON_BY_TIMEOUT_CAUSE) != set(ThermoEngineTimeoutCause):
    raise RuntimeError(
        'REASON_BY_TIMEOUT_CAUSE must cover every '
        'ThermoEngineTimeoutCause member'
    )
if set(STATUS_BY_TIMEOUT_CAUSE) != set(ThermoEngineTimeoutCause):
    raise RuntimeError(
        'STATUS_BY_TIMEOUT_CAUSE must cover every '
        'ThermoEngineTimeoutCause member'
    )
if 'unavailable' in set(STATUS_BY_TIMEOUT_CAUSE.values()):
    raise RuntimeError(
        'ThermoEngineTimeoutCause must not map to the engine-absence token'
    )
if not set(STATUS_BY_TIMEOUT_CAUSE.values()) <= _ALLOWED_TIMEOUT_STATUSES:
    raise RuntimeError(
        'ThermoEngineTimeoutCause status must be not_converged'
    )


def _require_timeout_cause(
    cause: ThermoEngineTimeoutCause | str,
) -> ThermoEngineTimeoutCause:
    if isinstance(cause, ThermoEngineTimeoutCause):
        return cause
    try:
        return ThermoEngineTimeoutCause(cause)
    except ValueError as exc:
        raise RuntimeError(
            f'unclassified ThermoEngineTimeoutCause {cause!r}; add a token'
        ) from exc


def timeout_reason(
    cause: ThermoEngineTimeoutCause,
    *,
    timeout_s: float,
) -> str:
    """Human string derived from *cause*. No default template."""
    try:
        parent = REASON_BY_TIMEOUT_CAUSE[cause]
    except KeyError as exc:
        raise RuntimeError(
            f'ThermoEngineTimeoutCause {cause!r} has no reason template; '
            'add one when adding a token'
        ) from exc
    return f'{parent} after {float(timeout_s):.1f}s'


def _timeout_message(
    cause: ThermoEngineTimeoutCause,
    *,
    timeout_s: float,
) -> str:
    return (
        f'{cause.value}: '
        f'{timeout_reason(cause, timeout_s=timeout_s)}'
    )


def classify_thermoengine_timeout_message(
    text: str,
) -> ThermoEngineTimeoutCause:
    """Closed-set classifier. Unknown text raises; it does not inherit."""
    raw = str(text or '')
    leading = _leading_timeout_cause_token(raw)
    if leading is not None:
        return leading
    matches = [
        cause for mark, cause in _TIMEOUT_MARKS if mark in raw
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise RuntimeError(
            'ambiguous ThermoEngine timeout marks; '
            f'{[cause.value for cause in matches]} in {raw!r}'
        )
    raise RuntimeError(
        'unclassified ThermoEngine timeout; '
        f'add a ThermoEngineTimeoutCause: {raw!r}'
    )


def _leading_timeout_cause_token(
    text: str,
) -> ThermoEngineTimeoutCause | None:
    head = str(text or '').replace('\n', ' ').strip()
    if not head:
        return None
    token = head.split(':', 1)[0].strip()
    try:
        return ThermoEngineTimeoutCause(token)
    except ValueError:
        return None


def thermoengine_timeout_cause_from_text(
    text: str,
) -> ThermoEngineTimeoutCause:
    """Classify *text* or raise. No default token."""
    return classify_thermoengine_timeout_message(text)


def thermoengine_timeout_cause_from_exception(
    exc: BaseException,
) -> ThermoEngineTimeoutCause | None:
    """Membership test. None means not a closed-set timeout cause.

    None is not a status. Callers must not mint refused / unavailable
    from it.
    """
    if isinstance(exc, ThermoEngineTimeoutError):
        return exc.cause
    if isinstance(exc, EngineWorkerTimeout):
        return ThermoEngineTimeoutCause.WARM_CALL_EQUILIBRIUM_TIMEOUT
    try:
        return classify_thermoengine_timeout_message(str(exc))
    except RuntimeError:
        return None


class ThermoEngineTimeoutError(TimeoutError):
    """Typed unfinished computation. The engine was invoked.

    Human string and status are derived from
    :class:`ThermoEngineTimeoutCause`. This is never engine-absence.
    """

    def __init__(
        self,
        cause: ThermoEngineTimeoutCause | str,
        *,
        timeout_s: float,
    ) -> None:
        self.cause = _require_timeout_cause(cause)
        self.timeout_s = float(timeout_s)
        super().__init__(
            _timeout_message(self.cause, timeout_s=self.timeout_s)
        )

    @property
    def backend_failure_category(self) -> str:
        return STATUS_BY_TIMEOUT_CAUSE[self.cause]


# Honest sequential token for a probe that never ran because a prior
# row tore the live transport down. Not refused (that is a row-local
# result), not unavailable (that is never-installed). Constant fields
# — never inherit the prior row's teardown.
THERMOENGINE_PRIOR_TRANSPORT_CLOSED_STATUS = 'not_attempted'
THERMOENGINE_PRIOR_TRANSPORT_CLOSED_REASON = (
    'ThermoEngine probe not attempted: a prior row closed the transport'
)
THERMOENGINE_PRIOR_TRANSPORT_CLOSED_MODE = 'not_attempted'

_FO2_BRACKET_MARK = 'outside the attainable Fe-redox bracket'
_FO2_ECHO_MARK = 'absolute fO2 echo outside tolerance'
_FO2_REQUIRES_IRON_MARK = 'cannot impose absolute fO2 without FeO/Fe2O3'
_FO2_SEED_MARK = (
    'Kress91 fO2 seed must have a positive finite ferric fraction below one'
)
_FO2_NONMONOTONIC_MARK = 'non-monotonic/buffered fO2 region'
_FO2_COLLAPSED_MARK = 'fO2 bracket collapsed in ferric-fraction space'
_FO2_IMPOSE_TOLERANCE_MARK = 'failed to impose absolute fO2 within tolerance'
_FO2_ECHO_LIQUID_MARK = 'cannot echo imposed fO2 without a liquid phase'
_FO2_ECHO_NONFINITE_MARK = 'returned a non-finite fO2 echo'
_FO2_TARGET_NOT_FINITE_MARK = 'absolute fO2 target must be finite'
_REFUSAL_MARKS: tuple[tuple[str, ThermoEngineRefusalCause], ...] = (
    (_FO2_BRACKET_MARK, ThermoEngineRefusalCause.FO2_OUTSIDE_ATTAINABLE_BRACKET),
    (_FO2_ECHO_MARK, ThermoEngineRefusalCause.FO2_ECHO_OUTSIDE_TOLERANCE),
    (_FO2_REQUIRES_IRON_MARK, ThermoEngineRefusalCause.FO2_REQUIRES_IRON),
    (_FO2_SEED_MARK, ThermoEngineRefusalCause.FO2_SEED_NOT_INTERIOR),
    (_FO2_NONMONOTONIC_MARK, ThermoEngineRefusalCause.FO2_NONMONOTONIC_BUFFERED),
    (_FO2_COLLAPSED_MARK, ThermoEngineRefusalCause.FO2_BRACKET_COLLAPSED),
    (_FO2_IMPOSE_TOLERANCE_MARK, ThermoEngineRefusalCause.FO2_IMPOSE_OUTSIDE_TOLERANCE),
    (_FO2_ECHO_LIQUID_MARK, ThermoEngineRefusalCause.FO2_ECHO_REQUIRES_LIQUID),
    (_FO2_ECHO_NONFINITE_MARK, ThermoEngineRefusalCause.FO2_ECHO_NONFINITE),
    (_FO2_TARGET_NOT_FINITE_MARK, ThermoEngineRefusalCause.FO2_TARGET_NOT_FINITE),
)
_FO2_FIELD_RE = re.compile(
    r'(requested|solved)=([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)'
)


def classify_thermoengine_refusal_message(
    text: str,
) -> ThermoEngineRefusalCause:
    """Closed-set classifier. Unknown text raises; it does not inherit.

    Only the message *prefix* may name a token (``{cause.value}: …``).
    Scanning every colon fragment would let a later debug label steal
    the cause. Legacy wire text without a prefix matches exactly one
    mark; zero or two-plus marks raise.
    """
    raw = str(text or '')
    leading = _leading_cause_token(raw)
    if leading is not None:
        return leading
    matches = [
        cause for mark, cause in _REFUSAL_MARKS if mark in raw
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise RuntimeError(
            'ambiguous ThermoEngine refusal marks; '
            f'{[cause.value for cause in matches]} in {raw!r}'
        )
    raise RuntimeError(
        'unclassified ThermoEngine out-of-domain refusal; '
        f'add a ThermoEngineRefusalCause: {raw!r}'
    )


def _leading_cause_token(text: str) -> ThermoEngineRefusalCause | None:
    head = str(text or '').replace('\n', ' ').strip()
    if not head:
        return None
    token = head.split(':', 1)[0].strip()
    try:
        return ThermoEngineRefusalCause(token)
    except ValueError:
        return None


def thermoengine_refusal_cause_from_text(
    text: str,
) -> ThermoEngineRefusalCause:
    """Classify *text* or raise. No default token."""
    return classify_thermoengine_refusal_message(text)


def thermoengine_refusal_cause_from_exception(
    exc: BaseException,
) -> ThermoEngineRefusalCause | None:
    """Membership test for keep-handle. None means not a closed-set cause.

    None is not a status. Callers must not mint refused / unavailable
    from it.
    """
    if isinstance(exc, ThermoEngineOutOfDomainError):
        return exc.cause
    try:
        return classify_thermoengine_refusal_message(str(exc))
    except RuntimeError:
        return None


def midrun_thermoengine_prior_close_result() -> tuple[str, str, str]:
    """Honest fields for a probe that never ran after a live close.

    Does not inspect the prior row. Status, reason, and mode are
    constants so a later probe cannot inherit teardown prose.
    """
    return (
        THERMOENGINE_PRIOR_TRANSPORT_CLOSED_STATUS,
        THERMOENGINE_PRIOR_TRANSPORT_CLOSED_REASON,
        THERMOENGINE_PRIOR_TRANSPORT_CLOSED_MODE,
    )


def _parse_fo2_field(text: str, name: str) -> float | None:
    for field_name, raw in _FO2_FIELD_RE.findall(str(text or '')):
        if field_name == name:
            return float(raw)
    return None


def reconstruct_thermoengine_out_of_domain_error(
    detail: str,
) -> 'ThermoEngineOutOfDomainError':
    cause = classify_thermoengine_refusal_message(detail)
    return ThermoEngineOutOfDomainError(
        cause,
        requested=_parse_fo2_field(detail, 'requested'),
        solved=_parse_fo2_field(detail, 'solved'),
    )


# One membership for typed ThermoEngine / worker failures. The freeze-gate
# and the liquidus finder import this tuple; they do not restate it.
# Declared ThermoEngine failures and the PetThermoTools origin tag /
# absence type. Catch sites import this tuple; they do not restate it.
DECLARED_THERMOENGINE_FAILURE_TYPES = (
    ThermoEngineOutOfDomainError,
    ThermoEngineIsolationError,
    ThermoEngineFO2UndefinedError,
    ThermoEngineNonFiniteField,
    ThermoEngineFO2OmittedError,
    ThermoEngineTimeoutError,
    ThermoEngineNotConvergedError,
    EngineWorkerTimeout,
    _PetThermoToolsExternalCallFailure,
    _PetThermoToolsUnavailable,
)


@dataclass(frozen=True)
class ThermoEngineFailureDisposition:
    """Type-keyed public disposition for one ThermoEngine failure."""

    status: str
    reason_code: str
    exception: BaseException


def thermoengine_failure_disposition_from_exception(
    exc: BaseException,
) -> ThermoEngineFailureDisposition:
    """Classify one failure by exception type, never attached attributes.

    Only the declared typed family, optional-import absence, and an
    origin-tagged PetThermoTools external call receive a disposition.
    A bare ``RuntimeError`` is not an engine origin. Every other type
    propagates.
    """

    if isinstance(exc, ThermoEngineOutOfDomainError):
        return ThermoEngineFailureDisposition(
            status=STATUS_BY_REFUSAL_CAUSE[exc.cause],
            reason_code=exc.cause.value,
            exception=exc,
        )
    if isinstance(exc, ThermoEngineIsolationError):
        return ThermoEngineFailureDisposition(
            status='refused',
            reason_code='thermoengine_isolation_required',
            exception=exc,
        )
    if isinstance(
        exc,
        (
            ThermoEngineFO2UndefinedError,
            ThermoEngineNonFiniteField,
            ThermoEngineFO2OmittedError,
            ThermoEngineNotConvergedError,
        ),
    ):
        return ThermoEngineFailureDisposition(
            status='not_converged',
            reason_code=str(exc.backend_status_reason),
            exception=exc,
        )
    if isinstance(exc, ThermoEngineTimeoutError):
        return ThermoEngineFailureDisposition(
            status=STATUS_BY_TIMEOUT_CAUSE[exc.cause],
            reason_code=exc.cause.value,
            exception=exc,
        )
    if isinstance(exc, EngineWorkerTimeout):
        normalized = ThermoEngineTimeoutError(
            ThermoEngineTimeoutCause.WARM_CALL_EQUILIBRIUM_TIMEOUT,
            timeout_s=exc.timeout_s,
        )
        return ThermoEngineFailureDisposition(
            status='not_converged',
            reason_code=normalized.cause.value,
            exception=normalized,
        )
    if isinstance(exc, ImportError):
        return ThermoEngineFailureDisposition(
            status='unavailable',
            reason_code='thermoengine_adapter_unavailable',
            exception=exc,
        )
    if isinstance(exc, _PetThermoToolsExternalCallFailure):
        return ThermoEngineFailureDisposition(
            status='not_converged',
            reason_code='not_converged',
            exception=exc,
        )
    raise exc


THERMOENGINE_WARM_CALL_TIMEOUT_S = 3.0
_DEFAULT_EQUILIBRATE_TIMEOUT_S = THERMOENGINE_WARM_CALL_TIMEOUT_S
# Smoke health-check is a COLD subprocess: spawn + import thermoengine +
# Berman MELTS Database + MELTSmodel + one absolute-fO2 equilibrate.
# The 8.0 s wall was quiet-box calibrated and expired at load ~58 while
# the same engine scored 114 ok rows in the same run. MAGEMIN's sibling
# quiet-box 2 s warm-call wall needed ~8x p99 headroom (15 s); this
# probe is colder than a warm call (import+construct are inside the
# wall) and lighter than MAGEMIN's 60 s liquidus-scan aggregate. 30 s
# is 10x the 3 s warm-call budget (covers import+construct+solve under
# contention) and half the 60 s equilibrate CLI default. Finite cap:
# not None, not inf.
THERMOENGINE_HEALTH_TIMEOUT_S = 30.0
_DEFAULT_HEALTH_TIMEOUT_S = THERMOENGINE_HEALTH_TIMEOUT_S
_DEFAULT_WATCHDOG_GRACE_S = 0.25
_THERMOENGINE_ADAPTER_VERSION = 'regolith-thermoengine-v2'


def _thermoengine_cache_identity(native_identity: str) -> str:
    return f'{native_identity} (adapter={_THERMOENGINE_ADAPTER_VERSION})'


_THERMOENGINE_LOG_DIR_ENV = 'REGOLITH_THERMOENGINE_LOG_DIR'


# Polymorph labels for the Berman-database pure phases P4a queries. Used for
# provenance only; the database symbol is the authoritative phase identity.
_TE_PURE_PHASE_POLYMORPH = {
    'Fo': 'forsterite',
    'Fa': 'fayalite',
    'Per': 'periclase',
    'Qz': 'quartz',
    'Crs': 'cristobalite',
    'Trd': 'tridymite',
    'En': 'orthoenstatite',
    'cEn': 'clinoenstatite',
    'pEn': 'protoenstatite',
    # Berman symbols. Corundum is Crn, Mg-Al spinel is Spl, andalusite is
    # And. Co / Sp / a are not phase symbols in this database.
    'Lm': 'lime',
    'Crn': 'corundum',
    'Spl': 'spinel',
    'And': 'andalusite',
    'Ky': 'kyanite',
    'Sil': 'sillimanite',
    # (a) rows, polymorph-confirmed first. Tokens are the phase names in
    # PurePhaseList.csv, not the Berman ClassName where those differ.
    # CaTs is calcium_tschermaks_pyroxene, not ca_al_pyroxene.
    # pWo is the second CaSiO3 crystal so unset CaSiO3 stays unresolved.
    'Rt': 'rutile',
    'Mag': 'magnetite',
    'An': 'anorthite',
    'Wo': 'wollastonite',
    'pWo': 'pseudowollastonite',
    'Gh': 'gehlenite',
    'Grs': 'grossular',
    'Hem': 'hematite',
    'Spn': 'sphene_titanite',
    'Kls': 'kalsilite',
    'Cal': 'calcite',
    'Ak': 'akermanite',
    'CaTs': 'calcium_tschermaks_pyroxene',
    'Mgs': 'magnesite',
    'Nph': 'nepheline',
    'Prp': 'pyrope',
    'Jd': 'jadeite',
    'Chr': 'chromite',
    'Mtc': 'monticellite',
    'Prv': 'perovskite',
}

# BermanStoichiometricPhases.m `#define QUARTZ_ADJUSTMENT -1291.0`, added
# to quartz H (and therefore G) on both branches when the process-wide
# QuartzBerman.quartzSettings.isQuartzCorrectionUsed flag is set.  Default
# is on.  Do not remove it.  The sub-373 K lambda integral (~-2.7 J and
# ~-0.0086 J/K) is an upstream artefact; it is not patched here.
_MELTS_QUARTZ_ADJUSTMENT_J = -1291.0


def _thermoengine_phase_formula(phase, symbol):
    return native.phase_formula(phase, symbol, access_error=PurePhaseAccessError)


def _quartz_provenance(database: str, *, applied: Optional[bool]) -> tuple[str, str]:
    """Database label plus warning naming the -1291 J flag state."""
    if applied is None:
        return database, (
            'MELTS QUARTZ_ADJUSTMENT=-1291 J flag '
            '(QuartzBerman.quartzSettings.isQuartzCorrectionUsed) could '
            'not be read; quartz H/G provenance is incomplete'
        )
    state = 'applied' if applied else 'not applied'
    labelled = (
        f'{database}; QUARTZ_ADJUSTMENT={_MELTS_QUARTZ_ADJUSTMENT_J:.0f} J '
        f'{state} (isQuartzCorrectionUsed={applied})'
    )
    warning = (
        f'MELTS quartz correction is {state}: QUARTZ_ADJUSTMENT='
        f'{_MELTS_QUARTZ_ADJUSTMENT_J:.0f} J '
        f'{"added to" if applied else "not added to"} quartz H and G '
        '(BermanStoichiometricPhases.m; process-wide switch, default on)'
    )
    return labelled, warning


def thermoengine_diagnostic_log_path(
    log_dir: str | os.PathLike[str] | None = None,
) -> Path:
    """Return the aggregate, append-only ThermoEngine diagnostic log path."""
    configured_dir = log_dir or os.environ.get(_THERMOENGINE_LOG_DIR_ENV)
    directory = Path(configured_dir) if configured_dir else Path(
        tempfile.gettempdir(), 'regolith-pyrolysis-simulator')
    return directory / 'thermoengine-diagnostics.log'


def _kress_seed(bulk_wt, target_fO2_log, temperature_C, pressure_bar) -> float:
    from simulator.fe_redox import (
        kress91_split,
        melt_mol_fractions_for_kress91,
    )
    seed = kress91_split(
        fO2_log=target_fO2_log,
        mol_fractions=melt_mol_fractions_for_kress91(bulk_wt),
        T_K=temperature_C + 273.15,
        pressure_bar=pressure_bar,
    )
    return float(seed['fe3'])


def _molar_mass_g_per_mol(name: str) -> float:
    return resolve_species_formula(name, None).molar_mass_kg_per_mol() * 1000.0


def _remote_error(exc):
    error = exc.__cause__ if isinstance(exc.__cause__, NativeError) else exc
    if isinstance(error, NativeError):
        remote = EngineWorkerRemoteError(
            error.native_type, error.message, error.traceback, error.disposition,
        )
        remote.details = _decode_numbers(error.details)
        remote.evidence = _decode_numbers(error.evidence)
        return remote
    return EngineWorkerRemoteError(type(exc).__name__, str(exc), '')


def _decode_numbers(value):
    if isinstance(value, dict):
        if 'nonfinite' in value:
            return float(value['nonfinite'])
        return {k: _decode_numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode_numbers(v) for v in value]
    if isinstance(value, bool):
        raise ProtocolError('unexpected boolean in ThermoEngine result')
    return value


def _payload(reply):
    if type(reply['solver_converged']) not in (bool, type(None)):
        raise ProtocolError('expected boolean solver_converged')
    reply = {k: v if k == 'solver_converged' else _decode_numbers(v) for k, v in reply.items()}
    for phase, potentials in reply['chem_potentials'].items():
        if potentials['source_basis'] == 'specific_gibbs_energy_J_g':
            mass = _molar_mass_g_per_mol(potentials['formula'])
            potentials['components'][phase] *= mass
            potentials.update(units='J/mol', molar_mass_g_mol=mass)
    for key in ('phases_present', 'warnings'):
        reply[key] = tuple(reply[key])
    return ThermoEnginePayload(**reply)


def _prepare(request, masses, oxides):
    if request.get('request_kind') == 'pure_phase':
        return request
    seed = None
    target = request['fO2_log']
    if target is not None and math.isfinite(target):
        bulk = native.positive_bulk(request['comp_wt'], oxides)
        if 'FeO' in bulk or 'Fe2O3' in bulk:
            seed = evidence_number(_kress_seed(
                bulk, float(target), float(request['temperature_C']),
                native.pressure_mpa_for(request['pressure_bar']) * 10.0,
            ))
    return dict(request, seed=seed, masses=masses,
                fO2_log=None if target is None else evidence_number(target),
                comp_wt={k: evidence_number(v) for k, v in request['comp_wt'].items()})


class ThermoEngineTransport:
    """ENKI ThermoEngine MELTS transport for one AlphaMELTS backend."""

    def __init__(
        self,
        *,
        model_name: str,
        activity_converter: ActivityConverter,
        equilibrate_timeout_s: float = _DEFAULT_EQUILIBRATE_TIMEOUT_S,
        health_timeout_s: float = _DEFAULT_HEALTH_TIMEOUT_S,
        diagnostic_log_dir: str | os.PathLike[str] | None = None,
        watchdog_grace_s: float = _DEFAULT_WATCHDOG_GRACE_S,
    ) -> None:
        self._model_name = str(model_name)
        self._melts_version, self._liq_model = native.model_versions(self._model_name)
        self._activity_converter = activity_converter
        self._equilibrate_timeout_s = max(
            1.0, float(equilibrate_timeout_s))
        health = float(health_timeout_s)
        if not math.isfinite(health):
            raise ValueError(
                'health_timeout_s must be a finite bound; unbounded is forbidden'
            )
        self._health_timeout_s = max(1.0, health)
        self._diagnostic_log_path = thermoengine_diagnostic_log_path(
            diagnostic_log_dir)
        self._watchdog_grace_s = max(0.0, float(watchdog_grace_s))
        self.engine_version = 'thermoengine unavailable'
        self._health_cache: dict[str, tuple[bool, str, float]] = {}
        self._worker = self._new_worker()

    def _new_worker(self, *, smoke=False):
        from simulator.fe_redox import KRESS91_MOL_FRACTION_OXIDES

        oxides = (*KRESS91_MOL_FRACTION_OXIDES, 'FeO', 'Fe2O3')
        masses = {}

        def launch(**options):
            # The slot imposes the effective call deadline, including longer overrides.
            options['call_timeout_s'] = sys.float_info.max
            if options['deadline'] is None:
                options['deadline'] = time.monotonic() + options['startup_timeout_s']
            runner = native.start(model_name=self._model_name, smoke=smoke, **options)
            inputs = runner.call(dict(request_kind='inputs', gas_constant=GAS_CONSTANT),
                                 deadline=options['deadline'])
            if not set(oxides).issubset(inputs['oxides']):
                raise ProtocolError('ThermoEngine lacks required Kress91 oxides')
            masses.clear()
            for name in (*inputs['endmembers'], *oxides):
                try:
                    masses[name] = _molar_mass_g_per_mol(name)
                except AccountingError:
                    # Only a positive weight requires proof of its formula.
                    continue
            if not smoke:
                self.registration = getattr(runner, "registration", None)
                self.engine_version = self._cache_version()
            return runner

        return RunnerWorker(
            name='ThermoEngine equilibrium', engine='thermoengine', start=launch,
            prepare=lambda request: _prepare(request, masses, oxides),
            project=self._project, remote_error=_remote_error,
            startup_timeout_s=30.0, call_timeout_s=self._equilibrate_timeout_s,
            diagnostic_log_path=None if smoke else self._diagnostic_log_path,
            watchdog_grace_s=self._watchdog_grace_s,
        )

    def initialize(self) -> bool:
        from simulator.melt_backend.alphamelts import activity_from_chem_potential

        self.close()
        if self._activity_converter is not activity_from_chem_potential:
            raise TypeError('ThermoEngine activity_converter must be activity_from_chem_potential')
        try:
            self._worker.start()
        except EngineWorkerRemoteError as exc:
            if exc.exc_name in ('ModuleNotFoundError', 'ImportError'):
                raise ImportError(exc.detail) from exc
            raise RuntimeError(
                f'ThermoEngine initialization failed: {exc.detail}\n'
                f'{exc.remote_traceback}'
            ) from exc
        except BaseException:
            self.close()
            raise
        return True

    @property
    def equilibrate_timeout_s(self) -> float:
        return self._equilibrate_timeout_s

    @property
    def health_timeout_s(self) -> float:
        return self._health_timeout_s

    @property
    def diagnostic_log_path(self) -> Path:
        """Well-known append log harvested after a worker timeout."""
        return self._diagnostic_log_path

    def close(self) -> None:
        """Idempotently stop the native worker and close both pipe ends."""
        self._worker.close()

    def _cache_version(self) -> str:
        config_version = cache_version_for('thermoengine')
        if config_version is not None:
            native_identity = config_version
        else:
            native_identity = (
                f'thermoengine MELTS {self._melts_version} '
                f'(liq_mod {self._liq_model})'
            )
            warn_legacy_once(
                'thermoengine',
                'engines.local.toml absent; using legacy ThermoEngine '
                'release identity for cache comparison',
            )
        return _thermoengine_cache_identity(native_identity)

    def clear_health_cache(self) -> None:
        self._health_cache.clear()

    def health_check(
        self,
        *,
        timeout_s: float | None = None,
        failure_cache_ttl_s: float = 30.0,
        force_refresh: bool = False,
    ) -> tuple[bool, str]:
        timeout = float(
            self._health_timeout_s if timeout_s is None else timeout_s
        )
        if not math.isfinite(timeout):
            raise ValueError(
                'health_check timeout_s must be a finite bound; '
                'unbounded is forbidden'
            )
        timeout = max(1.0, timeout)
        cache_key = f'{self._model_name}:{timeout:.3f}'
        cached = self._health_cache.get(cache_key)
        now = time.monotonic()
        if cached is not None and not force_refresh:
            ok, message, cached_at = cached
            ttl = max(0.0, float(failure_cache_ttl_s))
            if ok or (now - cached_at) < ttl:
                return ok, message

        try:
            self._smoke(timeout)
        except EngineWorkerTimeout:
            health = (False, _timeout_message(
                ThermoEngineTimeoutCause.SMOKE_EQUILIBRIUM_TIMEOUT, timeout_s=timeout,
            ))
        except (EngineWorkerRemoteError, OSError, RuntimeError, ValueError) as exc:
            detail = str(exc)
            if isinstance(exc, EngineWorkerRemoteError) and exc.remote_traceback:
                detail = exc.remote_traceback.strip().splitlines()[-1]
                if detail.startswith(f'{exc.exc_name}:') and exc.exc_name.startswith('ThermoEngine'):
                    detail = 'engines.alphamelts.thermoengine.' + detail
                detail = detail.replace(
                    '__main__.ThermoEngine', 'engines.alphamelts.thermoengine.ThermoEngine',
                ).replace('openvapour.engines.thermoengine.', 'engines.alphamelts.thermoengine.')
            health = (False, 'ThermoEngine smoke equilibrium failed'
                      + (f': {detail}' if detail else ''))
        else:
            health = (True, 'ThermoEngine smoke equilibrium completed')
        self._health_cache[cache_key] = (health[0], health[1], now)
        return health

    def _smoke(self, timeout):
        worker = self._new_worker(smoke=True)
        worker.startup_timeout_s = worker.call_timeout_s = timeout
        deadline = time.monotonic() + timeout
        target_fO2_log = -9.0
        try:
            worker.start(deadline=deadline)
            payload = worker.call(dict(
                temperature_C=1200.0,
                pressure_bar=1.0,
                fO2_log=target_fO2_log,
                comp_wt={
                    'SiO2': 49.0,
                    'TiO2': 1.5,
                    'Al2O3': 14.0,
                    'FeO': 10.0,
                    'Fe2O3': 1.0,
                    'MgO': 9.0,
                    'CaO': 11.0,
                    'Na2O': 2.5,
                    'K2O': 0.8,
                    'Cr2O3': 0.2,
                    'MnO': 0.2,
                    'P2O5': 0.3,
                },
            ), deadline=deadline)
            if (
                payload.solved_fO2_log is None
                or abs(float(payload.solved_fO2_log) - target_fO2_log) >= _FO2_ECHO_TOLERANCE
            ):
                raise RuntimeError(
                    'RuntimeError: ThermoEngine smoke equilibrium did not solve at requested absolute fO2: '
                    f'requested={target_fO2_log:g}, '
                    f'solved={payload.solved_fO2_log!r}'
                )
            positive_phase_mass_kg = sum(
                float(value)
                for value in payload.phase_masses_kg.values()
                if float(value) > 0.0
            )
            if not payload.phases_present or positive_phase_mass_kg <= 0.0:
                raise RuntimeError(
                    'RuntimeError: ThermoEngine smoke equilibrium returned no positive phase masses'
                )
        finally:
            worker.close()

    def equilibrate(
        self,
        *,
        temperature_C: float,
        pressure_bar: float,
        comp_wt: Mapping[str, float],
        fO2_log: Optional[float] = None,
        warnings: tuple[str, ...] = (),
        call_timeout_s: Optional[float] = None,
    ) -> ThermoEnginePayload:
        """Equilibrate with a hard deadline around all native solve calls."""
        if self._worker.process is None and self._worker.start_count == 0:
            raise ThermoEngineIsolationError(
                'ThermoEngine equilibrium requires an isolated worker; '
                'in-process native equilibrium is forbidden'
            )
        kwargs = {
            'temperature_C': temperature_C,
            'pressure_bar': pressure_bar,
            'comp_wt': dict(comp_wt),
            'fO2_log': fO2_log,
            'warnings': tuple(warnings),
        }
        try:
            if call_timeout_s is None:
                return self._worker.call(kwargs)
            return self._worker.call(
                kwargs, timeout_s=max(0.001, float(call_timeout_s))
            )
        except EngineWorkerRemoteError as exc:
            remote = exc
        exc_name = remote.exc_name
        detail = remote.detail
        child_traceback = remote.remote_traceback
        metadata = getattr(remote, 'details', None)
        if metadata and metadata.keys() == {'metadata_dropped'}:
            metadata = None
        if exc_name == 'ThermoEngineOutOfDomainError':
            # The published exception has always exposed the precision of its message.
            error = reconstruct_thermoengine_out_of_domain_error(detail)
            if metadata is not None:
                if detail != str(ThermoEngineOutOfDomainError(
                    metadata['cause'], requested=metadata['requested'], solved=metadata['solved'],
                )):
                    raise ProtocolError('inconsistent ThermoEngine refusal details')
        else:
            exception_type = {
                'ImportError': ImportError,
                'ModuleNotFoundError': ImportError,
                'TimeoutError': TimeoutError,
                'ValueError': ValueError,
                'ThermoEngineNonFiniteField': ThermoEngineNonFiniteField,
                'ThermoEngineFO2UndefinedError': ThermoEngineFO2UndefinedError,
                'ThermoEngineFO2OmittedError': ThermoEngineFO2OmittedError,
                'ThermoEngineNotConvergedError': ThermoEngineNotConvergedError,
            }.get(exc_name, RuntimeError)
            error = exception_type(
                f'ThermoEngine equilibrium failed: {detail}\n{child_traceback}'
            )
        if metadata:
            if metadata['status'] != getattr(error, 'backend_failure_category', None):
                raise ProtocolError('inconsistent ThermoEngine failure status')
            error.details = metadata
            for note in metadata['notes']:
                error.add_note(note)
        error.remote_traceback = child_traceback
        error.evidence = getattr(remote, 'evidence', [])
        error.failure_disposition = remote.failure_disposition
        raise error

    def pure_phase_properties(
        self,
        symbol: str,
        *,
        temperature_K: float,
        pressure_bar: float,
    ) -> PurePhaseProperties:
        """Per-formula standard-state G/S/Cp/H of one Berman-database phase.

        Runs inside the isolated warm worker (same native-solver isolation
        rule as equilibrate). Units: J/mol and J/(K mol) per formula unit;
        G/H are Berman apparent-formation quantities (elements referenced at
        298.15 K only), named by ``gibbs_convention``.
        """
        if self._worker.process is None and self._worker.start_count == 0:
            raise ThermoEngineIsolationError(
                'ThermoEngine pure-phase query requires an isolated worker; '
                'in-process native access is forbidden'
            )
        if not math.isfinite(temperature_K) or temperature_K <= 0.0:
            raise ValueError(
                f'pure_phase temperature_K must be finite and positive: '
                f'{temperature_K!r}'
            )
        if not math.isfinite(pressure_bar) or pressure_bar <= 0.0:
            raise ValueError(
                f'pure_phase pressure_bar must be finite and positive: '
                f'{pressure_bar!r}'
            )
        request = {
            'request_kind': 'pure_phase',
            'symbol': str(symbol),
            'temperature_K': float(temperature_K),
            'pressure_bar': float(pressure_bar),
        }
        try:
            return self._worker.call(request)
        except EngineWorkerRemoteError as exc:
            if exc.exc_name == 'PurePhaseUnknownSymbolError':
                raise PurePhaseUnknownSymbolError(exc.detail) from exc
            raise PurePhaseAccessError(
                f'ThermoEngine pure-phase query failed: {exc.detail}\n'
                f'{exc.remote_traceback}'
            ) from exc

    def _project(self, request, reply):
        if isinstance(reply, NativeError):
            return None
        if request.get('request_kind') != 'pure_phase':
            return _payload(reply)
        symbol = request['symbol']
        temperature_K = request['temperature_K']
        pressure_bar = request['pressure_bar']
        formula, values, correction = reply['formula'], reply['values'], reply['correction']
        if type(correction) not in (bool, type(None)):
            raise ProtocolError('expected boolean quartz correction')
        if any(type(v) not in (float, int) for v in values.values()):
            raise ProtocolError('expected numeric pure-phase properties')
        database = (
            f'Berman 1988 MELTS {self._melts_version} '
            f'(liq_mod {self._liq_model}; calib=True)'
        )
        warnings: list[str] = []
        if str(symbol) == 'Qz':
            database, quartz_warning = _quartz_provenance(
                database,
                applied=correction,
            )
            warnings.append(quartz_warning)
        return PurePhaseProperties(
            engine='thermoengine',
            phase_id=str(symbol),
            host_phase=None,
            polymorph=_TE_PURE_PHASE_POLYMORPH.get(str(symbol)),
            formula=formula,
            formula_basis=f'per 1 mol {formula}',
            database=database,
            gibbs_convention=GIBBS_CONVENTION_APPARENT_298,
            temperature_K=float(temperature_K),
            pressure_bar=float(pressure_bar),
            warnings=tuple(warnings),
            **values,
        )


def equilibrate_via_thermoengine(
    backend: Any,
    *,
    temperature_C: float,
    pressure_bar: float,
    fO2_log: float | None,
    composition_mol_by_account: Mapping[str, Mapping[str, float]],
    species_formula_registry: Mapping[str, Any],
) -> Any:
    """Run a standalone ThermoEngine backend."""
    backend_name = getattr(backend, 'backend_name', None)
    if backend_name != 'thermoengine':
        raise RuntimeError(
            'equilibrate_via_thermoengine requires backend_name == '
            f'"thermoengine"; got {backend_name!r}. Provider must dispatch another '
            'transport instead.'
        )
    return backend.equilibrate(
        temperature_C=float(temperature_C),
        pressure_bar=float(pressure_bar),
        fO2_log=None if fO2_log is None else float(fO2_log),
        composition_mol_by_account=composition_mol_by_account,
        species_formula_registry=species_formula_registry,
    )


def thermoengine_available(backend: Any) -> bool:
    """True when the backend has initialized the ThermoEngine path."""
    return (
        getattr(backend, 'backend_name', None) == 'thermoengine'
        and bool(backend.is_available())
    )


__all__ = (
    'STATUS_BY_REFUSAL_CAUSE',
    'STATUS_BY_TIMEOUT_CAUSE',
    'THERMOENGINE_HEALTH_TIMEOUT_S',
    'THERMOENGINE_PRIOR_TRANSPORT_CLOSED_MODE',
    'THERMOENGINE_PRIOR_TRANSPORT_CLOSED_REASON',
    'THERMOENGINE_PRIOR_TRANSPORT_CLOSED_STATUS',
    'ThermoEngineFO2OmittedError',
    'ThermoEngineFO2UndefinedError',
    'DECLARED_THERMOENGINE_FAILURE_TYPES',
    'ThermoEngineFailureDisposition',
    'ThermoEngineIsolationError',
    'ThermoEngineNonFiniteField',
    'ThermoEngineNotConvergedError',
    'ThermoEngineOutOfDomainError',
    'ThermoEnginePayload',
    'ThermoEngineRefusalCause',
    'ThermoEngineTimeoutCause',
    'ThermoEngineTimeoutError',
    'thermoengine_failure_disposition_from_exception',
    'ThermoEngineTransport',
    'classify_thermoengine_refusal_message',
    'classify_thermoengine_timeout_message',
    'equilibrate_via_thermoengine',
    'midrun_thermoengine_prior_close_result',
    'reconstruct_thermoengine_out_of_domain_error',
    'thermoengine_available',
    'thermoengine_diagnostic_log_path',
    'thermoengine_refusal_cause_from_exception',
    'thermoengine_refusal_cause_from_text',
    'thermoengine_timeout_cause_from_exception',
    'thermoengine_timeout_cause_from_text',
)
