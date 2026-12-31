"""
MAGEMin Silicate Phase Equilibrium Backend
===========================================

Adapter around MAGEMin (Riel et al.,
https://github.com/ComputationalThermodynamics/MAGEMin), an open-source
Gibbs free-energy minimiser for silicate phase equilibria.

MAGEMin is intended as a second-opinion silicate solver alongside
alphaMELTS:

    - Operates on the same 14-oxide MELTS basis used by the simulator
      (``simulator.state.OXIDE_SPECIES``), so shadow comparisons are
      straightforward.
    - Computes phase assemblage, modal abundances, liquid composition,
      and liquid fraction.
    - Does not compute vapor speciation — pair with VapoRock for the
      vapor-side.

License: see upstream MAGEMin repository (Riel et al.).  Cite:
    Riel N. et al., "MAGEMin, an efficient Gibbs energy minimizer
    for geodynamic modelling," G-cubed (paper).

Python bridge
-------------
MAGEMin has **no pure-PyPI package** — the clone ships zero Python
files, no ``setup.py``, no ``pyproject.toml``.  Its primary interface is
Julia (``MAGEMin_C.jl``); from Python it is reached either through that
Julia bridge or by driving the compiled ``MAGEMin`` binary over a
subprocess.  This adapter's supported, default path is **subprocess**:
``initialize()`` locates the compiled binary (sibling clone
``../MAGEMin/MAGEMin`` or ``engines/magemin/{,bin/}MAGEMin``) and
``_call_magemin`` invokes it with ``--Verb=0`` single-point arguments,
parsing the compact ``Phase :`` / ``Mode :`` stdout block.  The optional
``pymagemin`` / ``julia`` bridges are opt-in; the binary is the canonical
route.  See
``pyproject.toml`` ``[magemin]`` for the build path.

Intended call site
------------------
This adapter is intended to run in **shadow mode** alongside alphaMELTS
so that liquidus and modal predictions can be cross-checked.  Parity
tolerance for the shadow comparison is:

    - liquidus temperature ±50 K
    - modal abundance ±2 wt%

A divergence outside that envelope is logged as a warning (the simulator
continues with the authoritative backend).

**Not yet wired into any active call site** — nothing instantiates
``MAGEMinBackend`` outside the test suite, and ``_get_equilibrium`` has
no shadow/multiplexer runner that would call it alongside alphaMELTS.
That runner is future work (see the chemistry-kernel carve-out goal and
``engines/magemin/`` for the kernel-shadow scaffold).

Capabilities
------------
``silicate_melt=True`` (authoritative once gated by the host
configuration).  All other capability flags are False — MAGEMin does
not handle vapor, salt, sulfide matte, or metal alloy phases.

The library is imported lazily inside ``initialize()`` — the simulator
must remain importable and the test suite must run without MAGEMin
installed.

Authority posture
-----------------
MAGEMin is **shadow / diagnostic** for ``SILICATE_LIQUIDUS`` and
``SILICATE_EQUILIBRIUM`` — when a shadow runner exists it is to run
alongside the authoritative alphaMELTS path, never instead of it
(binding spec §3 authority matrix).  ``ledger_account_policies()``
returns no ledger-authoritative policy and ``equilibrate()`` never
populates ``EquilibriumResult.ledger_transition``: MAGEMin has no
``AtomLedger`` authority and must not be granted any.

"Diagnostic" here does NOT mean "harmless if selected as the active
backend."  ``equilibrate()`` populates ``phase_masses_kg`` with a
post-equilibrium phase assemblage but leaves ``ledger_transition`` as
``None`` — and ``simulator/core.py::_get_equilibrium`` *rejects* exactly
that combination, raising ``RuntimeError`` ("backend returned
post-equilibrium phase material without an AtomLedger transition").  So
selecting ``MAGEMinBackend`` as the active melt backend fails closed by
design; it is not silently ignored.  The honest consumer for MAGEMin is
a dedicated shadow comparator (see ``engines/magemin/parity.py``) that
diff-checks its result against the authoritative engine without routing
it through ``_get_equilibrium`` as an authoritative phase solver.

MAGEMin consumes only the cleaned silicate melt — non-melt ledger
accounts (gas, metal, salt, sulfide, halide) are filtered out before the
library is called.
"""

from __future__ import annotations

import builtins
import copy
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import contextmanager, nullcontext
from decimal import Decimal, InvalidOperation
import fcntl
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, NoReturn, Optional, Sequence, Tuple

from engines.domain_reason import OutOfDomainReason
from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET
from engines.magemin.domain import _validate_magemin_projection_with_reason
from simulator.fe_redox import RedoxState, normalize_redox_state
from simulator.oxygen_buffers import (
    ONEILL_QFM_TEMPERATURE_RANGE_K,
    oneill_qfm_log10_fO2_bar,
    _magemin_corrected_buffer_offset,
    _oneill_qfm_outside_reference_band,
)
from simulator.melt_backend.base import (
    CLEANED_MELT_ACCOUNT,
    DEFAULT_BACKEND_CAPABILITIES,
    EquilibriumResult,
    MeltBackend,
    MeltCompositionError,
    MeltOxideProjection,
    RealBackendAuthority,
    RealBackendFamily,
    liquid_fraction_from_phase_masses,
    projection_diagnostics_for_melt_input,
    project_melt_to_oxide_projection,
    split_cleaned_melt_account,
)
from simulator.engine_pool import (
    EngineWorkerDied,
    EngineWorkerPool,
    EngineWorkerPoolLifecycleError,
    EngineWorkerRemoteError,
    EngineWorkerTimeout,
    EngineWorkerUnavailable,
    WarmEngineWorker,
    _EngineSlotUnavailable,
)
from simulator.melt_backend.liquidus import (
    DEFAULT_LIQUIDUS_FINDER_MAX_T_C,
    LiquidusSampleError,
    LiquidusSolidusResult,
    find_liquidus_solidus_by_fraction,
)
from simulator.melt_backend.pure_phase import (
    GIBBS_CONVENTION_APPARENT_298,
    PurePhaseAccessError,
    PurePhaseBulkMismatchError,
    PurePhaseProperties,
    PurePhaseUnknownSymbolError,
    PurePhaseUnsupportedDatabaseError,
)
from simulator.state import OXIDE_SPECIES
from simulator.scalar_boundary import finite_float, is_declared_real_scalar
from simulator.feedstock_composition import (
    feot_equivalent_moles,
    iron_oxide_values,
    total_fe,
)


# dump_function.c:1514 prints log10(fO2) with %e (six fractional digits).
# For a 10-99-dex log that rounds at 5e-6 dex; two readouts in the correction
# plus six-decimal n serialization (s=1.0000202 dex/n) bound roundoff at
# 1.05e-5 dex. Round that bound up to one significant digit: 2e-5 dex.
# This is a text-resolution tolerance, not a fit to an equilibrium result.
_MAGEMIN_FO2_TOL_DEX = 2.0e-5


# 2026-07-23 B1 gate-2 warm-gateway residue: per-call hard wall raised
# 2.0 -> 15.0 s. The 2.0 s wall was calibrated for an uncontended slot-free
# machine; measured under 6-way concurrent MAGEMin load on top of a full
# xdist gate (18 workers, M5 MacBook Pro): p50 = 0.16 s, p90 = 0.41 s,
# p99 = 1.73 s, max = 1.98 s, with 10/767 calls crossing the 2.0 s wall.
# Every crossing surfaced as EngineWorkerTimeout -> provider
# 'not_converged'/'unavailable' -> the freeze-gate curve silently fell back
# from the MAGEMin gate dispatch to the backend/kernel liquidus source,
# shifting wall-deposit/redox values ~0.1-0.5 % on warm xdist gateways
# (the coating-SHA / split_path[lunar] drift class). The timeout value does
# NOT touch physics: warm and cold subprocess results are byte-identical
# (tests/test_engine_worker_live_determinism.py A/B), so this only moves
# when the hard wall fires. 15.0 s gives ~8x headroom over the measured p99.
MAGEMIN_WARM_CALL_TIMEOUT_S = 15.0
_MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_CHARS = 8192
_MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_ENTRIES = 16
_MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_NAME_CHARS = 48
_MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_VALUE_CHARS = 64
_MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_ARG_CHARS = 128
_MAGEMIN_SUBPROCESS_LOCK_DIR = Path(
    # TMPDIR differs between dispatches and xdist workers; slots must not.
    '/tmp',
    'regolith-pyrolysis-simulator',
)
_MAGEMIN_SUBPROCESS_LOCK = _MAGEMIN_SUBPROCESS_LOCK_DIR / (
    f'magemin-subprocess-{os.getuid()}.lock'
)
_MAGEMIN_ENGINE_VERSION_CACHE: Dict[Tuple[str, int, int, int], str] = {}
_MAGEMIN_ENGINE_VERSION_CACHE_LOCK = threading.Lock()


def _magemin_subprocess_slot_count() -> int:
    """Host-wide launch limit; retain the existing SLOTS override as an alias."""
    raw = os.environ.get(
        'REGOLITH_MAGEMIN_MAX_CONCURRENCY',
        os.environ.get('REGOLITH_MAGEMIN_SLOTS', ''),
    )
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 0
    if value >= 1:
        return value
    return 2


def _magemin_subprocess_env() -> Dict[str, str]:
    """Single-rank CLI policy: no TCP BTL or GPU/GUI topology discovery."""
    env = os.environ.copy()
    loopback = 'lo0' if sys.platform == 'darwin' else 'lo'
    env.update({
        # Open MPI 5: self suffices for one rank; ob1 owns BTL selection.
        'OMPI_MCA_btl': 'self',
        'OMPI_MCA_pml': 'ob1',
        # Runtime control traffic is separate from the MPI data BTL.
        'PMIX_MCA_ptl_base_if_include': loopback,
        'PRTE_MCA_prte_if_include': loopback,
        # The installed hwloc 2.13 build offers opencl, but no other GPU plugin.
        'HWLOC_COMPONENTS': '-opencl',
        'MPLBACKEND': 'Agg',
    })
    env.pop('DISPLAY', None)
    return env


class MAGEMinSubprocessSlotWaitExceeded(_EngineSlotUnavailable):
    """All MAGEMin slots remained occupied beyond their holder limits."""


@contextmanager
def _magemin_subprocess_slot(timeout_s: float) -> Iterator[None]:
    """Wait for a host slot. Only unchanged, overdue holders can stall us."""
    lock_files = []
    try:
        try:
            _MAGEMIN_SUBPROCESS_LOCK_DIR.mkdir(parents=True, exist_ok=True)
            for index in range(_magemin_subprocess_slot_count()):
                path = (
                    _MAGEMIN_SUBPROCESS_LOCK if index == 0
                    else _MAGEMIN_SUBPROCESS_LOCK.with_suffix(f'.slot{index}')
                )
                lock_files.append(path.open('a+b', buffering=0))
            # Cold calls share one timeout across both buffer attempts. Warm
            # callers pass the pool envelope (spawn slack + handshake + job +
            # watchdog and cleanup). Allow twice the longest limit, ours
            # included: an older checkout may hold the slot behind the record
            # of a short call. Never time the queue as a whole.
            previous = None
            unchanged_since = time.monotonic()
            report_at = unchanged_since + 600
            while True:
                # Equal records prove one holder from the end of the scan that
                # first saw it to the start of this one. A waiter paused around
                # either scan must not count its own pause.
                scan_started = time.monotonic()
                holders = []
                records = []
                for lock_file in lock_files:
                    fd = lock_file.fileno()
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        record = os.pread(fd, 128, 0)
                        records.append(record)
                        # A legacy holder can inherit a killed writer's record.
                        # A dead PID cannot prove a stall on a mixed-version host.
                        try:
                            pid = int(record.split()[0]) if record.endswith(b'\n') else 0
                            if pid > 0:
                                os.kill(pid, 0)
                            else:
                                record = b''
                        except (OSError, ValueError, IndexError, OverflowError):
                            record = b''
                        holders.append(record)
                        continue
                    lock_file.truncate(0)
                    lock_file.write(
                        f'{os.getpid()} {time.monotonic()} {timeout_s}\n'.encode()
                    )
                    break
                else:
                    if scan_started >= report_at:
                        logging.getLogger(__name__).warning(
                            'Waiting ten minutes for a MAGEMin slot, holders=%r', records
                        )
                        report_at = math.inf
                    if holders != previous:
                        previous = holders
                        unchanged_since = time.monotonic()
                    try:
                        limits = [float(record.split()[2]) for record in holders]
                    except (IndexError, ValueError):
                        pass
                    else:
                        if scan_started - unchanged_since > 2 * max(timeout_s, *limits):
                            raise MAGEMinSubprocessSlotWaitExceeded(
                                f'MAGEMin stalled subprocess slots: {holders!r}'
                            )
                    time.sleep(0.01)
                    continue
                break
        except OSError as exc:
            raise _EngineSlotUnavailable(
                f'MAGEMinSubprocessSlotUnavailable: {exc}'
            ) from exc
        try:
            yield
        finally:
            # Older checkouts acquire the lock without publishing a record.
            try:
                try:
                    lock_file.truncate(0)
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except OSError as exc:
                raise _EngineSlotUnavailable(
                    f'MAGEMin subprocess slot release failed: {exc}'
                ) from exc
    finally:
        for lock_file in lock_files:
            lock_file.close()


@dataclass(frozen=True)
class _MAGEMinBulkProjection:
    database: str
    order: Tuple[str, ...]
    vector: Tuple[float, ...]
    composition_wt_pct: Dict[str, float]
    warnings: Tuple[str, ...]
    dropped_components: Tuple[str, ...] = ()
    # (component, mass fraction of the post-merge bulk). Empty unless the
    # ig-order fold dropped something. Not a silent solve of that bulk.
    dropped_component_mass_fractions: Tuple[Tuple[str, float], ...] = ()
    merged_components: Tuple[str, ...] = ()
    source_sum_wt_pct: float = 0.0
    projected_sum_wt_pct: float = 0.0


def _bootstrap_magemin_subprocess_worker(
    binary_path: str,
    database: str,
    config: Mapping[str, Any],
):
    backend = MAGEMinBackend()
    backend._binary_path = Path(binary_path)
    backend._database = str(database)
    backend._config = dict(config)
    backend._bridge = 'subprocess'
    backend._available = True
    return backend, str(binary_path)


def _handle_magemin_subprocess_request(backend, request, _errlog):
    return backend._call_magemin_subprocess(
        slot_held=True,
        bulk_projection=request['bulk_projection'],
        temperature_C=request['temperature_C'],
        pressure_kbar=request['pressure_kbar'],
        fO2_log=request['fO2_log'],
        call_timeout_s=request.get('call_timeout_s'),
        capture_native_activities=bool(request.get('capture_native_activities')),
    )


def _dropped_account_species(
    composition_mol_by_account: Mapping[str, Mapping[str, float]],
) -> Dict[str, Tuple[str, ...]]:
    result: Dict[str, Tuple[str, ...]] = {}
    for account, species_mol in composition_mol_by_account.items():
        account_name = str(account)
        if account_name == CLEANED_MELT_ACCOUNT:
            continue
        species = sorted(
            str(name)
            for name, mol in (species_mol or {}).items()
            if float(mol) > 0.0
        )
        if species:
            result[account_name] = tuple(species)
    return result


# Notice flag / backend_status_reason. Projection payload still uses
# VapoRock's `input_composition_projected` reason token.
COMPOSITION_PROJECTED = 'composition_projected'
MAGEMIN_MODE_VECTOR_MASS_DEFICIT = 'magemin_mode_vector_mass_deficit'
DEFAULT_MAGEMIN_DATABASE = 'ig'
DEFAULT_MAGEMIN_BRIDGE = 'subprocess'
DEFAULT_MAGEMIN_FO2_BUFFER = 'qfm'


class _MAGEMinModeVectorMassDeficit(RuntimeError):
    """A finite MAGEMin mode row omits part of the input mass."""

    def __init__(
        self,
        *,
        mode_sum: float,
        parsed_modes: List[Tuple[str, float]],
    ) -> None:
        self.mode_sum = float(mode_sum)
        self.deficit = 1.0 - self.mode_sum
        self.parsed_modes = tuple(
            (str(name), float(fraction)) for name, fraction in parsed_modes
        )
        super().__init__(
            'MAGEMin Mode vector must sum to 1.0; '
            f'got {self.mode_sum:.9g}'
        )


class _MAGEMinEngineCallError(RuntimeError):
    """An exception raised by a MAGEMin engine call, with its source type."""

    def __init__(
        self,
        exception_type: str,
        message: str,
        *,
        failure_disposition: Optional[str] = None,
    ) -> None:
        self.exception_type = exception_type
        self.engine_message = message
        self.failure_disposition = failure_disposition
        super().__init__(f'{exception_type}: {message}')


class _MAGEMinDeclaredInputError(_MAGEMinEngineCallError):
    """A caller-declared scalar could not be admitted for an engine call."""


class _MAGEMinEngineLifecycleError(_MAGEMinEngineCallError):
    """A MAGEMin worker or budget lifecycle failure."""


def _magemin_bridge_failure_error(exc: Exception) -> _MAGEMinEngineCallError:
    """Retain a typed numerical disposition for third-party bridge failures."""
    if isinstance(exc, _MAGEMinEngineCallError):
        return exc
    infrastructure_errors = (
        EngineWorkerDied,
        EngineWorkerPoolLifecycleError,
        EngineWorkerUnavailable,
    )
    disposition = (
        None
        if isinstance(exc, infrastructure_errors)
        else 'magemin_bridge_numerical_failure'
    )
    return _MAGEMinEngineCallError(
        type(exc).__name__,
        str(exc),
        failure_disposition=disposition,
    )


_MAGEMIN_FAILURE_REASON_BY_EXCEPTION = {
    # Existing gate and battery readers classify on the ``timeout`` token.
    'MAGEMinAggregateBudgetExceeded': 'magemin_aggregate_budget_timeout',
    'EngineWorkerDied': 'magemin_engine_worker_died',
    'EngineWorkerPoolLifecycleError': (
        'magemin_engine_worker_unavailable'
    ),
    'EngineWorkerUnavailable': 'magemin_engine_worker_unavailable',
    'TimeoutExpired': 'magemin_subprocess_timeout',
    'MAGEMinProcessExit': 'nonzero_exit',
    'FileNotFoundError': 'missing_binary',
    'MAGEMinOutputError': 'parse_empty_output',
}
_MAGEMIN_WORKER_LIFECYCLE_EXCEPTION_PREFIXES = (
    'EngineWorker',
    'MAGEMinAggregateBudget',
)
MAGEMIN_WORKER_LIFECYCLE_REASONS = frozenset(
    reason
    for exception_type, reason in _MAGEMIN_FAILURE_REASON_BY_EXCEPTION.items()
    if exception_type.startswith(_MAGEMIN_WORKER_LIFECYCLE_EXCEPTION_PREFIXES)
)
_MAGEMIN_UNTYPED_FAILURE_REASON = 'magemin_untyped_failure'


def _normalize_magemin_equilibrium_result(
    result: EquilibriumResult,
) -> EquilibriumResult:
    """Backstop non-success returns that bypass a typed failure path."""
    if result.status == 'ok':
        return result
    diagnostics = dict(result.diagnostics or {})
    diagnostics['backend_status'] = result.status
    if not diagnostics.get('backend_status_reason'):
        diagnostics.update({
            'backend_status_reason': _MAGEMIN_UNTYPED_FAILURE_REASON,
            'magemin_untyped_failure_diagnostic_gap': True,
        })
    result.diagnostics = diagnostics
    return result


def _admit_magemin_call_scalars(
    temperature_C: Any,
    pressure_bar: Any,
    fO2_log: Any,
    call_timeout_s: Any,
) -> Tuple[float, float, float, Optional[float]]:
    """Admit declared call scalars, or raise the typed input refusal.

    ``float()`` on a missing or non-numeric temperature, pressure, fO2, or
    declared call timeout used to become ``not_converged`` only because
    equilibrate's broad catch laundered the TypeError/ValueError. Raise
    that refusal here so the call boundary stays narrow. ``None`` is an
    omitted timeout budget, not an invalid scalar, and stays unset.
    """
    declared = [temperature_C, pressure_bar, fO2_log]
    timeout_declared = call_timeout_s is not None
    if timeout_declared:
        declared.append(call_timeout_s)
    admitted: List[float] = []
    for value in declared:
        if not is_declared_real_scalar(value, allow_numeric_str=True):
            raise _MAGEMinDeclaredInputError(
                'TypeError',
                'declared scalar must be numeric',
            )
        try:
            admitted.append(float(value))
        except (TypeError, ValueError) as exc:
            raise _MAGEMinDeclaredInputError(
                type(exc).__name__,
                str(exc),
            ) from exc
    scalar_names = ('temperature_C', 'pressure_bar', 'fO2_log')
    if timeout_declared:
        scalar_names += ('call_timeout_s',)
    for name, value in zip(scalar_names, admitted):
        if not math.isfinite(value):
            raise _MAGEMinDeclaredInputError(
                'ValueError',
                f'{name} must be finite',
            )
    admitted_timeout = admitted[3] if timeout_declared else None
    return admitted[0], admitted[1], admitted[2], admitted_timeout


def _raise_magemin_output_invalid(
    message: str,
    cause: Optional[BaseException] = None,
) -> NoReturn:
    """Known-invalid MAGEMin output, not a defect in the parser."""
    if cause is None:
        raise _MAGEMinEngineCallError('MAGEMinOutputError', message)
    raise _MAGEMinEngineCallError('MAGEMinOutputError', message) from cause


def _as_mapping(value: Any) -> Mapping[str, Any] | None:
    if isinstance(value, Mapping):
        return value
    return None


def diagnostics_name_composition_projected(
    diagnostics: Mapping[str, Any] | None,
) -> bool:
    """True when a payload is the ig-order drop refusal, at any nesting the
    provider envelope uses. Does not invent a mass fraction."""
    if not isinstance(diagnostics, Mapping):
        return False
    containers: list[Mapping[str, Any]] = [diagnostics]
    nested = _as_mapping(diagnostics.get('backend_diagnostics'))
    if nested is not None:
        containers.append(nested)
    for container in containers:
        reason = container.get('backend_status_reason')
        if reason == COMPOSITION_PROJECTED:
            return True
        projection = _as_mapping(container.get('input_composition_projection'))
        if projection is None:
            continue
        if _as_mapping(projection.get(COMPOSITION_PROJECTED)) is not None:
            return True
        if projection.get('reason') == 'input_composition_projected' and (
            projection.get('dropped_bulk_components')
        ):
            return True
    notice = _as_mapping(diagnostics.get('composition_projected_notice'))
    if notice is not None and notice.get('dropped_components'):
        return True
    return False


def _validated_projected_mass_fraction(
    component: str,
    value: Any,
) -> float:
    try:
        fraction = float(value)
    except (TypeError, ValueError) as exc:
        raise MeltCompositionError(
            'composition_projected_invalid_mass_fraction: '
            f'{component}={value!r}'
        ) from exc
    if not math.isfinite(fraction) or fraction < 0.0 or fraction > 1.0:
        raise MeltCompositionError(
            'composition_projected_invalid_mass_fraction: '
            f'{component}={value!r}'
        )
    return fraction


def composition_projected_liquidus_notice(
    diagnostics: Mapping[str, Any] | None,
) -> Dict[str, Any] | None:
    """Predict-and-flag notice for an ig-order drop, or None.

    Each dropped component is named with its mass fraction of the bulk
    MAGEMin folded. A missing fraction is not filled in: the caller must
    not pretend the drop was measured as zero.
    """
    if not isinstance(diagnostics, Mapping):
        return None
    direct = _as_mapping(diagnostics.get('composition_projected_notice'))
    if direct is not None and direct.get('dropped_components'):
        rows = []
        for row in direct.get('dropped_components') or ():
            if not isinstance(row, Mapping):
                return None
            name = str(row.get('component') or '')
            if not name:
                raise MeltCompositionError(
                    'composition_projected_missing_component'
                )
            if 'mass_fraction' not in row:
                raise MeltCompositionError(
                    'composition_projected_missing_mass_fraction: '
                    f'{name}'
                )
            rows.append({
                'component': name,
                'mass_fraction': _validated_projected_mass_fraction(
                    name,
                    row['mass_fraction'],
                ),
            })
        band = _as_mapping(direct.get('certified_band')) or {}
        return {
            'kind': COMPOSITION_PROJECTED,
            'reason': COMPOSITION_PROJECTED,
            'authority': str(direct.get('authority') or 'extrapolated'),
            'certified_band': {
                'engine': str(band.get('engine') or 'magemin'),
                'database': str(band.get('database') or ''),
                'bulk_components': [
                    str(item) for item in (band.get('bulk_components') or ())
                ],
            },
            'dropped_components': rows,
        }

    containers: list[Mapping[str, Any]] = [diagnostics]
    nested = _as_mapping(diagnostics.get('backend_diagnostics'))
    if nested is not None:
        containers.append(nested)
    for container in containers:
        projection = _as_mapping(container.get('input_composition_projection'))
        if projection is None:
            continue
        block = _as_mapping(projection.get(COMPOSITION_PROJECTED))
        if block is None:
            continue
        components = [str(name) for name in (block.get('dropped_components') or ())]
        fractions = dict(block.get('dropped_component_mass_fractions') or {})
        if not components:
            continue
        if any(name not in fractions for name in components):
            missing = next(name for name in components if name not in fractions)
            raise MeltCompositionError(
                'composition_projected_missing_mass_fraction: '
                f'{missing}'
            )
        return {
            'kind': COMPOSITION_PROJECTED,
            'reason': COMPOSITION_PROJECTED,
            'authority': 'extrapolated',
            'certified_band': {
                'engine': 'magemin',
                'database': str(projection.get('magemin_database') or ''),
                'bulk_components': [
                    str(item)
                    for item in (projection.get('magemin_bulk_order') or ())
                ],
            },
            'dropped_components': [
                {
                    'component': name,
                    'mass_fraction': _validated_projected_mass_fraction(
                        name,
                        fractions[name],
                    ),
                }
                for name in components
            ],
        }
    return None


def _magemin_dropped_mass_fraction(
    bulk_projection: _MAGEMinBulkProjection,
) -> float:
    source_sum = float(bulk_projection.source_sum_wt_pct)
    if source_sum <= 0.0:
        return 0.0
    dropped_wt = max(
        0.0,
        source_sum - float(bulk_projection.projected_sum_wt_pct),
    )
    return dropped_wt / source_sum


def _magemin_bulk_projection_details(
    bulk_projection: Optional[_MAGEMinBulkProjection],
) -> Dict[str, Any]:
    if bulk_projection is None:
        return {}

    bulk_dropped = tuple(bulk_projection.dropped_components)
    bulk_merged = tuple(bulk_projection.merged_components)
    dropped_fractions = {
        str(name): float(fraction)
        for name, fraction in bulk_projection.dropped_component_mass_fractions
    }
    details: Dict[str, Any] = {
        'magemin_database': bulk_projection.database,
        'magemin_bulk_order': list(bulk_projection.order),
        'magemin_bulk_projected_components': sorted(
            str(k) for k in bulk_projection.composition_wt_pct
        ),
    }
    if bulk_dropped:
        dropped_mass_fraction = _magemin_dropped_mass_fraction(bulk_projection)
        details['dropped_bulk_components'] = list(bulk_dropped)
        details['dropped_mass_fraction'] = dropped_mass_fraction
        details['dropped_component_mass_fractions'] = dict(dropped_fractions)
        details['magemin_projected_composition_wt_pct'] = {
            str(name): float(value)
            for name, value in bulk_projection.composition_wt_pct.items()
        }
        details[COMPOSITION_PROJECTED] = {
            'dropped_components': list(bulk_dropped),
            'dropped_mass_fraction': dropped_mass_fraction,
            'dropped_component_mass_fractions': dict(dropped_fractions),
        }
    if bulk_merged:
        details['merged_bulk_components'] = list(bulk_merged)
    if bulk_projection.source_sum_wt_pct > 0.0:
        details['bulk_source_sum_wt_pct'] = bulk_projection.source_sum_wt_pct
        details['bulk_projected_sum_wt_pct'] = (
            bulk_projection.projected_sum_wt_pct
        )
        details['bulk_dropped_wt_pct'] = max(
            0.0,
            bulk_projection.source_sum_wt_pct
            - bulk_projection.projected_sum_wt_pct,
        )
    return details


# ----------------------------------------------------------------------
# Pure-phase registry and stdout/matlab parsers (diagnostic accessor)
# ----------------------------------------------------------------------

# Absolute wt-fraction tolerance for the SYS-row bulk-echo guard.  The KLB1
# fallback moves SiO2 by ~0.38 wt-fraction.  Measured against live output
# (2026-09 review): MAGEMin's 1e-4 mol floor substitution moves every absent
# oxide by 1-2.5e-4 wt-fraction, worst case MgO = 8.7e-4 in the periclase
# run — so 3e-3 holds ~3.4x headroom over the substitution noise while the
# KLB1 trap misses by two orders of magnitude.  The substitution constant is
# upstream-version-dependent; if a future MAGEMin raises it past ~1e-3 this
# guard false-refuses and the tolerance must be re-measured, not loosened
# blindly.
_MAGEMIN_BULK_ECHO_TOL = 3.0e-3

# Central-difference half-width for S/Cp/H from the pure-endmember gbase:
# S = -dG/dT, Cp = -T d²G/dT², H = G + T*S.  Chosen because the printed G
# is coarse (pure phases %+10f kJ = 1e-3 J; solution endmembers %+12.5f kJ
# = 0.01 J) but a 10 K stencil still resolves Cp.  Measured on this binary
# at 298.15 K and 1000 K for q/fo/per/en/crst, comparing δ = 5, 10, 20 K:
# |S(5)−S(10)| ≤ 0.01 J/K and |S(10)−S(20)| ≤ 0.04 J/K; the worst Cp
# spread is fo at 1000 K, 175.60 (δ=5) vs 175.20 (δ=10) vs 175.10 (δ=20),
# i.e. 0.4 J/K.  Print-quantization bound on that second difference is
# ~T*√6*0.01/δ² ≈ 0.25 J/K at 1000 K.  Both sit under the 1–2 % JANAF
# bands (~1 J/K on S, ~1–2 J/K on Cp), so the derivative is the pure
# endmember's property, not a noisy proxy.
_MAGEMIN_FD_DELTA_K = 10.0

# ds62 Landau temperature of ig quartz (TC_endmembers.c "q", 847.0 K).
# The experimental α–β point is 573 °C = 846.15 K, inside the same ±δ
# window.  A stencil that contains it mixes the two branches and
# misattributes the lambda Cp spike; the result is still returned, flagged.
_MAGEMIN_QUARTZ_LAMBDA_K = 847.0


@dataclass(frozen=True)
class _MAGEMinPurePhaseSpec:
    """How to reach one phase's standard-state properties in the ig DB."""

    host_phase: Optional[str]  # solution host ('ol','fper','opx'); None = PP
    endmember: str             # symbol in the Verb=1 endmember table
    formula: str               # formula unit of the returned mol basis
    formula_basis: str         # basis note incl. divisor derivation
    formula_divisor: float     # engine formula units per `formula` unit
    polymorph: str
    bulk_wt_pct: Mapping[str, float]


# Bulk vectors are wt% in ig oxide names.  Derivation of the stoichiometric
# bulks (CIAAW masses: Mg 24.305, Si 28.085, O 15.999):
#   MgO      40.3044 ; MgSiO3   100.3887 ; Mg2SiO4 140.6931 g/mol
#   enstatite bulk: SiO2 60.0843/100.3887 = 59.8515, MgO 40.3044/100.3887
#   forsterite bulk: SiO2 60.0843/140.6931 = 42.7059, MgO 80.6088/140.6931
# The periclase bulk carries a token SiO2=1e-6 because upstream
# src/toolkit.c retrieve_bulk_PT honors --Bulk only when its first (SiO2)
# component is > 0; zero falls back to the KLB1 test bulk silently (the
# guard below refuses the run if the SYS echo ever disagrees).
_MAGEMIN_PURE_PHASES: Mapping[str, _MAGEMinPurePhaseSpec] = {
    'fo': _MAGEMinPurePhaseSpec(
        host_phase='ol',
        endmember='fo',
        formula='Mg2SiO4',
        formula_basis='per 1 mol Mg2SiO4',
        formula_divisor=1.0,
        polymorph='forsterite',
        bulk_wt_pct={'SiO2': 42.7059, 'MgO': 57.2941},
    ),
    'per': _MAGEMinPurePhaseSpec(
        host_phase='fper',
        endmember='per',
        formula='MgO',
        formula_basis='per 1 mol MgO',
        formula_divisor=1.0,
        polymorph='periclase',
        bulk_wt_pct={'SiO2': 1.0e-6, 'MgO': 100.0},
    ),
    # ig opx 'en' endmember is Mg2Si2O6 (HP ds6 orthopyroxene basis), so all
    # per-formula properties are divided by 2 onto the JANAF MgSiO3 basis.
    'en': _MAGEMinPurePhaseSpec(
        host_phase='opx',
        endmember='en',
        formula='MgSiO3',
        formula_basis='per 1 mol MgSiO3 (engine endmember Mg2Si2O6 / 2)',
        formula_divisor=2.0,
        polymorph='orthoenstatite',
        bulk_wt_pct={'SiO2': 59.8515, 'MgO': 40.1485},
    ),
    'q': _MAGEMinPurePhaseSpec(
        host_phase=None,
        endmember='q',
        formula='SiO2',
        formula_basis='per 1 mol SiO2',
        formula_divisor=1.0,
        polymorph='quartz',
        bulk_wt_pct={'SiO2': 100.0},
    ),
    'crst': _MAGEMinPurePhaseSpec(
        host_phase=None,
        endmember='crst',
        formula='SiO2',
        formula_basis='per 1 mol SiO2',
        formula_divisor=1.0,
        polymorph='cristobalite',
        bulk_wt_pct={'SiO2': 100.0},
    ),
    'trd': _MAGEMinPurePhaseSpec(
        host_phase=None,
        endmember='trd',
        formula='SiO2',
        formula_basis='per 1 mol SiO2',
        formula_divisor=1.0,
        polymorph='tridymite',
        bulk_wt_pct={'SiO2': 100.0},
    ),
    # ig pure phases cor/and/ky/sill. No spinel entry: host spl's endmembers
    # are nsp, isp, nhc, ihc, nmt, imt, pcr, qndm. nsp is ordered normal
    # spinel and is not JANAF Al-089. Corundum carries the same token SiO2
    # as periclase so retrieve_bulk_PT honors --Bulk.
    # Al2SiO5 bulk from ledger CIAAW weights (Al 26.9815385, Si 28.085,
    # O 15.999): Al2O3 101.960077, SiO2 60.083, Al2SiO5 162.043077 g/mol;
    # SiO2 37.0780 wt%, Al2O3 62.9220 wt%.
    'cor': _MAGEMinPurePhaseSpec(
        host_phase=None,
        endmember='cor',
        formula='Al2O3',
        formula_basis='per 1 mol Al2O3',
        formula_divisor=1.0,
        polymorph='corundum',
        bulk_wt_pct={'SiO2': 1.0e-6, 'Al2O3': 100.0},
    ),
    'and': _MAGEMinPurePhaseSpec(
        host_phase=None,
        endmember='and',
        formula='Al2SiO5',
        formula_basis='per 1 mol Al2SiO5',
        formula_divisor=1.0,
        polymorph='andalusite',
        bulk_wt_pct={'SiO2': 37.0780, 'Al2O3': 62.9220},
    ),
    'ky': _MAGEMinPurePhaseSpec(
        host_phase=None,
        endmember='ky',
        formula='Al2SiO5',
        formula_basis='per 1 mol Al2SiO5',
        formula_divisor=1.0,
        polymorph='kyanite',
        bulk_wt_pct={'SiO2': 37.0780, 'Al2O3': 62.9220},
    ),
    'sill': _MAGEMinPurePhaseSpec(
        host_phase=None,
        endmember='sill',
        formula='Al2SiO5',
        formula_basis='per 1 mol Al2SiO5',
        formula_divisor=1.0,
        polymorph='sillimanite',
        bulk_wt_pct={'SiO2': 37.0780, 'Al2O3': 62.9220},
    ),
    # (a) rows the ig accessor can reach. wt% are the ds636 Comp vector
    # (TC_endmembers.c arr_em_db_tc_ds636) times oxide_info molar masses
    # (TC_init_database.c: SiO2 60.08, Al2O3 101.96, CaO 56.08, MgO 40.30,
    # Na2O 61.98, TiO2 79.88), 4 d.p. half-up. Comp atom count equals the
    # literature formula, so formula_divisor is 1. Hosts are igneous_db
    # pure phases (TC_init_database.c) or a G_SS_ig_* EM_tmp symbol
    # (tc_gss_function.c). A ds636 name that is neither is not entered.
    # gr/py: half-up sums to 99.9999 / 100.0001; the 0.0001 wt% remainder
    # is on the oxide with the largest |remainder| (CaO, MgO).
    'an': _MAGEMinPurePhaseSpec(
        host_phase='fsp',
        endmember='an',
        formula='CaAl2Si2O8',
        formula_basis='per 1 mol CaAl2Si2O8 (ds636 Comp line 10283, atoms 13)',
        formula_divisor=1.0,
        polymorph='anorthite',
        bulk_wt_pct={'SiO2': 43.1919, 'Al2O3': 36.6499, 'CaO': 20.1582},
    ),
    'ru': _MAGEMinPurePhaseSpec(
        host_phase=None,
        endmember='ru',
        formula='TiO2',
        formula_basis='per 1 mol TiO2 (ds636 Comp line 10539, atoms 3)',
        formula_divisor=1.0,
        # igneous_db lists ru and does not name it. Unset, so rutile and
        # anatase stay unresolved.
        polymorph='',
        bulk_wt_pct={'SiO2': 1.0e-6, 'TiO2': 100.0},
    ),
    'sph': _MAGEMinPurePhaseSpec(
        host_phase=None,
        endmember='sph',
        formula='CaTiSiO5',
        formula_basis='per 1 mol CaTiSiO5 (ds636 Comp line 9603, atoms 8)',
        formula_divisor=1.0,
        polymorph='',
        bulk_wt_pct={'SiO2': 30.6468, 'CaO': 28.6064, 'TiO2': 40.7468},
    ),
    'cats': _MAGEMinPurePhaseSpec(
        host_phase='cpx',
        endmember='cats',
        formula='CaAl2SiO6',
        formula_basis='per 1 mol CaAl2SiO6 (ds636 Comp line 9747, atoms 10)',
        formula_divisor=1.0,
        # Holland–Powell name on this endmember. Not ca_al_pyroxene.
        polymorph='ca_tschermak_pyroxene',
        bulk_wt_pct={'SiO2': 27.5445, 'Al2O3': 46.7449, 'CaO': 25.7106},
    ),
    'gr': _MAGEMinPurePhaseSpec(
        host_phase='g',
        endmember='gr',
        formula='Ca3Al2Si3O12',
        formula_basis='per 1 mol Ca3Al2Si3O12 (ds636 Comp line 9251, atoms 20)',
        formula_divisor=1.0,
        polymorph='',
        bulk_wt_pct={'SiO2': 40.0142, 'Al2O3': 22.6356, 'CaO': 37.3502},
    ),
    'py': _MAGEMinPurePhaseSpec(
        host_phase='g',
        endmember='py',
        formula='Mg3Al2Si3O12',
        formula_basis='per 1 mol Mg3Al2Si3O12 (ds636 Comp line 9227, atoms 20)',
        formula_divisor=1.0,
        polymorph='',
        bulk_wt_pct={'SiO2': 44.7135, 'Al2O3': 25.2940, 'MgO': 29.9925},
    ),
    'jd': _MAGEMinPurePhaseSpec(
        host_phase='cpx',
        endmember='jd',
        formula='NaAlSi2O6',
        formula_basis='per 1 mol NaAlSi2O6 (ds636 Comp line 9715, atoms 10)',
        formula_divisor=1.0,
        polymorph='jadeite',
        bulk_wt_pct={'SiO2': 59.4469, 'Al2O3': 25.2214, 'Na2O': 15.3317},
    ),
    'mont': _MAGEMinPurePhaseSpec(
        host_phase='ol',
        endmember='mont',
        formula='CaMgSiO4',
        formula_basis='per 1 mol CaMgSiO4 (ds636 Comp line 9091, atoms 7)',
        formula_divisor=1.0,
        polymorph='',
        bulk_wt_pct={'SiO2': 38.3996, 'CaO': 35.8430, 'MgO': 25.7574},
    ),
}

# Decimal shape is the printed gbase/factor. nan/inf must reach the
# finiteness gate; a decimal-only match dropped those pure-phase tokens
# before any diagnostic existed. Case follows the engine's own spelling.
# The sign stays inside the capture. An outer \+? used to eat the factor's
# leading plus, so the recorded raw token for '+nan' was 'nan'.
_MAGEMIN_GBASE_TOKEN = r'[+-]?(?:\d+\.\d+|nan|inf)'
_MAGEMIN_PP_GBASE_RE = re.compile(
    rf'^\s*([A-Za-z0-9_]+):\s+({_MAGEMIN_GBASE_TOKEN})\s+'
    rf'({_MAGEMIN_GBASE_TOKEN})\s*$',
    re.IGNORECASE,
)
_MAGEMIN_SS_BLOCK_RE = re.compile(r'^\s*([a-z][a-z0-9]*):\s*$')
_MAGEMIN_STATUS_RE = re.compile(
    r'^\s*Status\s+:\s+(-?\d+)(?:\s+\[([^\]]+)\])?\s*$',
    re.MULTILINE,
)
# PrintOutput writes this whenever verbose is not -1, including --Verb=0.
# Example: "Mass residual      : +5.34576e-06" (non-negative BR_norm).
_MAGEMIN_MASS_RESIDUAL_RE = re.compile(
    r'^\s*Mass residual\s*:\s*'
    r'([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)',
    re.MULTILINE,
)
# Green's closure at 16c8dabfa: math.isclose(sum, 1, abs_tol=1e-4) with
# every token in [0, 1]. Those rows stay the raw floats, byte-identical
# to green.
_MODE_GREEN_CLOSURE_ABS = 1.0e-4
# d-367: "we can't refuse pedantically when it provides an unphysical 0
# result" and "we want to flag bugs but let's fix it with a warning in
# the meantime". Physics re-ruling 2026-11-10 overrides the ticket text
# that still refused a lone 1.0002. A sum or token excess up to 1e-3 is
# renormalised onto a mode_vector_renormalised notice carrying the raw
# tokens, the raw sum, and the Mass residual. Above 1e-3 the typed
# refusal stays. The solver residual is recorded and is not the bound.
# Deficits outside the green closure stay typed refusals; the ruling
# covers sum excess only.
#
# Premise. The finder decides on F (liquid fraction) at two thresholds
# (liquidus.py): solid θ_s = solid_epsilon = 1e-3 (F > θ_s), and liquid
# θ_l = 1 - liquid_epsilon = 0.999 (F >= θ_l). Renormalising a mode
# vector with sum S = 1 + δ, 0 < δ <= 1e-3, gives F' = F/S.
# Algebra. F - F' = F·δ/(1+δ) < δ. A decision can flip only if F lies
# within δ of a threshold:
# - liquidus: θ_l <= F < θ_l·S;
# - solidus: the analogous window.
# Example: the printed "1.00003 0.00008" gives
# F' = 1.00003/1.00011 = 0.99992 >= 0.999, so it does not flip.
# Map to temperature. A flip moves the bracket by ΔT <= δ / |dF/dT|
# at the crossing. The finder's tolerance_C (2 K) is unaffected iff
# |dF/dT| >= δ / tolerance_C = 1e-3 / 2 K = 5e-4 per K.
# Units: δ is dimensionless and |dF/dT| is 1/K, so ΔT is in K.
# Sanity: a basalt melting interval of ~200 K averages dF/dT ~ 5e-3
# per K, 10x the requirement, and the curve is steeper near the
# liquidus. Do not rely on that average. When a renormalised sample
# takes part in a threshold decision, the finder computes the local
# slope from the two bracketing samples, s = |ΔF/ΔT|, attaches
# ΔT_bound = δ/s to the notice, and sets
# renormalisation_may_shift_bracket when ΔT_bound > tolerance_C.
# The result is kept (d-367). Raw F > 1 is unphysical; F' removes it,
# and the computed ΔT_bound states what remains.
_MODE_RENORMALISE_CAP = Decimal('0.001')


def _close_printed_mode_vector(
    names: Sequence[str],
    values: Sequence[str],
) -> tuple[
    str,
    list[tuple[str, float]],
    list[tuple[str, Decimal, str, float]],
    Decimal,
]:
    """Classify one printed MAGEMin mode vector. The only closure decision.

    Invariant: every printed vector is exactly one of
    - raw floats, when it is inside green's 1e-4 closure and every token
      is in [0, 1], or the printed decimal sum is already 1;
    - a renormalisation, when the raw sum exceeds 1 by at most 1e-3 and
      every token is in [0, 1+1e-3]. Stored fractions are the raw tokens
      divided by the raw sum, and the closure residual is written onto
      the largest component so a positive quotient is not replaced by 0.
      A lone 1.0002 and hour 156 are this class;
    - a typed refusal: a token outside [0, 1+1e-3] (including 1.0011), a
      mass deficit outside the green closure, or a sum excess above 1e-3.

    No branch stores a silent un-normalised success, and no branch turns a
    positive token into 0. The Mass residual is not an input: it cannot
    move a vector between these classes. Duplicate phase names are summed
    only after this decision.
    """
    raw_rows: list[tuple[str, Decimal, str, float]] = []
    for name, raw in zip(names, values):
        try:
            token = Decimal(raw)
        except InvalidOperation as exc:
            _raise_magemin_output_invalid(
                f'MAGEMin Mode token for {name!r} is not numeric: {raw!r}',
                exc,
            )
        if (
            not token.is_finite()
            or token < 0
            or token > Decimal(1) + _MODE_RENORMALISE_CAP
        ):
            _raise_magemin_output_invalid(
                f'MAGEMin Mode token for {name!r} is invalid: {raw!r}'
            )
        # float(raw), not float(Decimal), so a raw row matches green.
        raw_rows.append((name, token, raw, float(raw)))
    float_modes = [
        (name, fraction) for name, _token, _raw, fraction in raw_rows
    ]
    float_sum = sum(fraction for _name, fraction in float_modes)
    green_closed = (
        all(0.0 <= fraction <= 1.0 for _name, fraction in float_modes)
        and math.isclose(
            float_sum, 1.0, rel_tol=0.0, abs_tol=_MODE_GREEN_CLOSURE_ABS,
        )
    )
    raw_sum = sum(
        (token for _name, token, _raw, _fraction in raw_rows),
        Decimal(0),
    )
    excess = raw_sum - Decimal(1)
    if green_closed or excess == 0:
        return 'raw', float_modes, raw_rows, raw_sum
    # Deficits outside green's closure stay typed refusals. A token
    # above 1 cannot make a deficit while every other token is
    # non-negative, so this is the in-range deficit path the ruling
    # left unchanged.
    token_above_one = any(
        token > Decimal(1) for _name, token, _raw, _fraction in raw_rows
    )
    if not token_above_one and float_sum < 1.0:
        raise _MAGEMinModeVectorMassDeficit(
            mode_sum=float(raw_sum),
            parsed_modes=float_modes,
        )
    # Sum or token excess up to 1e-3: divide the whole vector by the
    # raw sum. The cap is _MODE_RENORMALISE_CAP, not the Mass residual.
    if Decimal(0) < excess <= _MODE_RENORMALISE_CAP:
        scaled = [
            float(token / raw_sum)
            for _name, token, _raw, _fraction in raw_rows
        ]
        # The closure residual goes to the largest component. Writing it
        # onto the last token erases a positive trace: Mode 1.0002 1e-20
        # rounds liquid to 1, then 1 - 1 = 0 and the olivine is dropped.
        # d-367 forbids that silent zero (controller ruling 2026-11-10).
        # A tie keeps the later index, which is the old last-token
        # assignment when that token is one of the largest. For a finite
        # sum of the others, largest + (1 - that sum) is 1.
        largest = max(
            range(len(scaled)),
            key=lambda index: (scaled[index], index),
        )
        scaled[largest] = 1.0 - sum(
            value for index, value in enumerate(scaled) if index != largest
        )
        parsed_modes = [
            (name, value)
            for (name, _token, _raw, _fraction), value in zip(
                raw_rows, scaled,
            )
        ]
        return 'renormalised', parsed_modes, raw_rows, raw_sum
    _raise_magemin_output_invalid(
        'MAGEMin Mode vector must sum to 1.0; '
        f'got {float(raw_sum):.9g}'
    )


def _record_mode_bracket_notices(
    diagnostics: dict,
    warnings_out: list,
    notices: list[dict],
    tolerance_C: float,
) -> None:
    """Copy finder-annotated mode notices onto the liquidus result.

    The finder writes ``delta_T_bound`` and, when that bound exceeds
    ``tolerance_C``, ``renormalisation_may_shift_bracket`` onto the same
    dict the sample returned. This only surfaces that decision.
    """
    if not notices:
        return
    diagnostics['magemin_mode_token_notices'] = [
        dict(notice) for notice in notices
    ]
    for notice in notices:
        if notice.get('renormalisation_may_shift_bracket') is not True:
            continue
        bound = notice.get('delta_T_bound')
        if isinstance(bound, (int, float)) and math.isfinite(float(bound)):
            bound_text = f'{float(bound):.6g} K'
        else:
            bound_text = 'unbounded'
        warnings_out.append(
            'MAGEMin mode renormalisation may shift a bracket '
            f'(delta_T_bound {bound_text}; '
            f'tolerance_C {float(tolerance_C):g} K; '
            f'raw sum {notice.get("raw_sum")})'
        )


def _parse_magemin_mass_residual(stdout: str) -> Optional[Decimal]:
    """Last ``Mass residual`` magnitude, or None when that line is absent.

    ``--Verb=0`` prints the line. The value is stored on a
    ``mode_vector_renormalised`` notice. It does not set the closure
    bound: see ``_MODE_RENORMALISE_CAP``. A missing or negative token
    is not a residual norm, so the notice records none.
    """
    matches = _MAGEMIN_MASS_RESIDUAL_RE.findall(stdout)
    if not matches:
        return None
    try:
        value = Decimal(matches[-1])
    except InvalidOperation:
        return None
    if not value.is_finite() or value < 0:
        return None
    return value


@dataclass(frozen=True)
class _GbaseNonFinite:
    """One non-finite Verb=1 gbase token, with the raw text the engine printed."""

    phase: str
    field: str
    raw_token: str
    context: str


def _nonfinite_gbase_message(context: str, token: str) -> str:
    return (
        f'MAGEMin gbase table value for {context} is not finite: '
        f'{token!r}; refusing engine output'
    )


_UNRELATED_GBASE_NONFINITE_PREFIX = (
    'ignored non-finite MAGEMin gbase value in an unrequested phase: '
)


def _unrelated_gbase_nonfinite_note(fault: _GbaseNonFinite) -> str:
    return (
        f'{_UNRELATED_GBASE_NONFINITE_PREFIX}'
        f'phase {fault.phase}, field {fault.field}, '
        f'raw token {fault.raw_token!r}'
    )


def _unrelated_gbase_nonfinite_notes(warnings: Sequence[str]) -> Tuple[str, ...]:
    """Sentences this parser recorded for a phase the read did not request."""
    return tuple(
        item
        for item in warnings
        if item.startswith(_UNRELATED_GBASE_NONFINITE_PREFIX)
    )


_UNRELATED_GBASE_FIELDS_RE = re.compile(
    r'^phase (?P<phase>\S+), field (?P<field>\S+), '
    r"raw token '(?P<raw>[^']*)'$"
)


def _unrelated_gbase_nonfinite_fields(
    text: str,
) -> Optional[Tuple[str, str, str]]:
    """(phase, field, raw token) from one diagnostic sentence.

    The raw token is the engine's printed spelling, sign included.
    """
    if not text.startswith(_UNRELATED_GBASE_NONFINITE_PREFIX):
        return None
    match = _UNRELATED_GBASE_FIELDS_RE.match(
        text[len(_UNRELATED_GBASE_NONFINITE_PREFIX):]
    )
    if match is None:
        return None
    return match.group('phase'), match.group('field'), match.group('raw')


def _read_gbase_token(
    token: str,
    *,
    context: str,
    phase: str,
    field: str,
    nonfinite: Optional[List[_GbaseNonFinite]],
) -> Optional[float]:
    """Parse one gbase token.

    An unscoped parse (``nonfinite is None``) refuses any non-finite token.
    A scoped parse records it and returns None so the caller can keep the
    rest of the table. ``float()`` ValueError still propagates.
    """
    value = float(token)
    if math.isfinite(value):
        return value
    if nonfinite is None:
        raise PurePhaseAccessError(_nonfinite_gbase_message(context, token))
    nonfinite.append(
        _GbaseNonFinite(
            phase=phase,
            field=field,
            raw_token=token,
            context=context,
        )
    )
    return None


def _parse_magemin_gbase_tables(
    stdout: str,
    nonfinite: Optional[List[_GbaseNonFinite]] = None,
) -> Tuple[Dict[str, Tuple[float, float]], Dict[str, Dict[str, float]]]:
    """Parse the Verb=1 pre-minimisation gbase table.

    Returns ({pp_name: (gbase_kJ_per_mol_formula, factor)},
             {ss_host: {endmember: gbase_kJ_per_mol_formula}}).
    First occurrence wins; the table is printed once before levelling.
    With ``nonfinite`` omitted, any non-finite token refuses the table.
    With a list, those tokens are recorded and omitted from the numeric
    maps so a later selector can refuse only the phase it asked for.
    A short solution row is still not a complete endmember vector: its
    finite tokens are kept only when the row also carries a non-finite
    token that had to be read. An all-finite short row stays dropped.
    """
    pp: Dict[str, Tuple[float, float]] = {}
    ss: Dict[str, Dict[str, float]] = {}
    lines = stdout.splitlines()
    for i, line in enumerate(lines):
        m = _MAGEMIN_PP_GBASE_RE.match(line)
        if m:
            name = m.group(1)
            if name in pp:
                continue
            gbase = _read_gbase_token(
                m.group(2),
                context=name,
                phase=name,
                field='gbase',
                nonfinite=nonfinite,
            )
            factor = _read_gbase_token(
                m.group(3),
                context=f'{name} factor',
                phase=name,
                field='factor',
                nonfinite=nonfinite,
            )
            if gbase is not None and factor is not None:
                pp[name] = (gbase, factor)
            continue
        m = _MAGEMIN_SS_BLOCK_RE.match(line)
        if (
            m
            and i + 3 < len(lines)
            and lines[i + 1].strip().startswith('----')
            and m.group(1) not in ss
        ):
            host = m.group(1)
            names = lines[i + 2].split()
            raws = lines[i + 3].split()
            # zip ignores trailing raw tokens. A short row used to be
            # skipped before those tokens were read, so a nan on it never
            # reached the gate. Read the paired tokens first.
            parsed: Dict[str, float] = {}
            block_faults: List[_GbaseNonFinite] = []
            try:
                for endmember, raw in zip(names, raws):
                    value = _read_gbase_token(
                        raw,
                        context=f'{host}:{endmember}',
                        phase=host,
                        field=endmember,
                        nonfinite=block_faults if nonfinite is not None else None,
                    )
                    if value is not None:
                        parsed[endmember] = value
            except ValueError:
                continue
            if nonfinite is not None:
                nonfinite.extend(block_faults)
            short = len(raws) < len(names)
            if short and not block_faults:
                continue
            ss[host] = parsed
    return pp, ss


# Verb=1 'Status : N [label]' (upstream src/MAGEMin.c PrintStatus):
# 0 success; 1/2 success under-relaxed; 3/4 failure.  -1 has no label: the
# PGE guard sets it when the mass residual stays > 1e-3 or a saturated
# component's chemical potential is non-negative (src/PGE_function.c).
# Measured at true 1 bar on this binary: fo returns 0; q, per, en, crst
# and trd return -1.  Refusing -1 would drop every phase but forsterite.
# G/S/Cp/H come from the pre-minimisation gbase, which is printed before
# that guard, so -1 is warned and the numbers are kept.  3/4, a missing
# line, and any unrecognized code still refuse: a failed or unverifiable
# run does not get to supply G.
_MAGEMIN_STATUS_FAILURE_LABELS = {
    3: 'failure, reached maximum iterations',
    4: 'failure, terminated due to slow convergence or divergence',
}


def _parse_magemin_solver_status(stdout: str) -> Optional[int]:
    """Last 'Status : N' of the Verb=1 computation summary; None if absent."""
    matches = _MAGEMIN_STATUS_RE.findall(stdout)
    if not matches:
        return None
    return int(matches[-1][0])


def _check_magemin_solver_status(stdout: str, warnings: List[str]) -> None:
    """Typed refusal on a failed/unverifiable solve; warning on guard trips."""
    status = _parse_magemin_solver_status(stdout)
    if status is None:
        raise PurePhaseAccessError(
            'MAGEMin Verb=1 output carries no Status line; the run cannot '
            'be verified as a completed minimisation'
        )
    if status == 0:
        return
    if status == 1 or status == 2:
        message = f'MAGEMin solver status {status} (success, under-relaxed)'
    elif status == -1:
        message = (
            'MAGEMin solver status -1 (PGE mass-residual/chemical-potential '
            'guard; the common outcome for near-pure bulks). Returned '
            'G/S/Cp/H derive from the pre-minimisation endmember table and '
            'do not depend on the minimisation.'
        )
    else:
        label = _MAGEMIN_STATUS_FAILURE_LABELS.get(status)
        raise PurePhaseAccessError(
            f'MAGEMin solver status {status}'
            + (f' [{label}]' if label else ' [unrecognized]')
            + '; refusing output from a failed minimisation'
        )
    if message not in warnings:
        warnings.append(message)


def _gbase_fault_is_requested(
    spec: _MAGEMinPurePhaseSpec,
    fault: _GbaseNonFinite,
) -> bool:
    """True when the non-finite token is a value of the phase being read."""
    if spec.host_phase is None:
        return fault.phase == spec.endmember
    return fault.phase == spec.host_phase and fault.field == spec.endmember


def _magemin_endmember_gbase_kJ(
    spec: _MAGEMinPurePhaseSpec,
    stdout: str,
    notes: Optional[List[str]] = None,
) -> float:
    """Endmember gbase in kJ per engine formula unit at the probe's (T, P).

    A non-finite token on another phase is recorded on ``notes`` and does
    not refuse this read. The requested phase's own token still refuses
    with the same text as an unscoped table parse. Mode-vector and SYS
    totals are not read here.
    """
    nonfinite: List[_GbaseNonFinite] = []
    pp_gbase, ss_endmember_gbase = _parse_magemin_gbase_tables(
        stdout, nonfinite=nonfinite
    )
    for fault in nonfinite:
        if _gbase_fault_is_requested(spec, fault):
            raise PurePhaseAccessError(
                _nonfinite_gbase_message(fault.context, fault.raw_token)
            )
    if notes is not None:
        for fault in nonfinite:
            message = _unrelated_gbase_nonfinite_note(fault)
            if message not in notes:
                notes.append(message)
    if spec.host_phase is None:
        entry = pp_gbase.get(spec.endmember)
        g_kJ = entry[0] if entry is not None else None
    else:
        g_kJ = ss_endmember_gbase.get(spec.host_phase, {}).get(spec.endmember)
    if g_kJ is None:
        raise PurePhaseAccessError(
            f'MAGEMin ig endmember table lacks {spec.endmember!r} '
            f'(host {spec.host_phase!r}); cannot certify phase identity'
        )
    return g_kJ


def _lambda_stencil_warning(endmember: str, temperature_K: float) -> Optional[str]:
    """Flag a finite-difference stencil straddling a known lambda point.

    Only quartz carries a lambda term in the ig (ds62) phase map over this
    accessor's domain; the centred stencil across 846.15 K mixes the alpha
    and beta branches' G(T) and misattributes the lambda Cp spike.
    """
    if (
        endmember == 'q'
        and abs(temperature_K - _MAGEMIN_QUARTZ_LAMBDA_K)
        <= _MAGEMIN_FD_DELTA_K
    ):
        return (
            'finite-difference stencil straddles the alpha-beta quartz '
            f'lambda transition ({_MAGEMIN_QUARTZ_LAMBDA_K:g} K); S/Cp/H '
            'mix the two branches and Cp is misattributed across the spike'
        )
    return None


def _parse_magemin_sys_oxide_row(
    matlab_text: str,
) -> Optional[Dict[str, float]]:
    """The SYS row of the matlab 'Oxide compositions [wt fr]' block.

    Unparsable or non-finite values make the row unparseable (None) so the
    bulk-echo guard refuses typed instead of comparing against a NaN (a NaN
    comparison is False and would pass the guard silently).
    """
    in_block = False
    header: List[str] = []
    for line in matlab_text.splitlines():
        if line.startswith('Oxide compositions'):
            in_block = True
            continue
        if not in_block:
            continue
        tokens = line.split()
        if not tokens:
            if header:
                break
            continue
        if not header:
            header = tokens
            continue
        if tokens[0] == 'SYS':
            try:
                values = [float(t) for t in tokens[1:]]
            except ValueError:
                return None
            if len(values) != len(header):
                return None
            if not all(math.isfinite(v) for v in values):
                return None
            return dict(zip(header, values))
    return None


def _assert_magemin_bulk_echo(
    requested_wt_pct: Mapping[str, float],
    matlab_text: str,
) -> None:
    """KLB1-trap guard: the SYS oxide row must equal the requested bulk.

    Upstream src/toolkit.c honors --Bulk only when its first component
    (SiO2 in ig) is > 0, else silently minimizes the default KLB1 bulk.
    Comparing the matlab SYS row against the request catches that and any
    future bulk-mangling regression.  The 'O' column is excluded: the qfm
    buffer pseudo-phase carries oxygen into the system by design.
    """
    sys_row = _parse_magemin_sys_oxide_row(matlab_text)
    if sys_row is None:
        raise PurePhaseBulkMismatchError(
            'matlab dump lacks a parseable SYS oxide row; cannot verify '
            'the bulk MAGEMin actually ran'
        )
    total = sum(float(v) for v in requested_wt_pct.values())
    if total <= 0.0:
        raise PurePhaseBulkMismatchError('requested bulk sums to zero')
    order = MAGEMinBackend._DB_BULK_ORDERS['ig']
    for ig_name in order:
        if ig_name == 'O':
            continue  # buffer-controlled component
        sys_name = 'FeO' if ig_name == 'FeOt' else ig_name
        got = sys_row.get(sys_name)
        if got is None:
            raise PurePhaseBulkMismatchError(
                f'matlab SYS row lacks oxide column {sys_name!r}'
            )
        want = float(requested_wt_pct.get(ig_name, 0.0)) / total
        if abs(got - want) > _MAGEMIN_BULK_ECHO_TOL:
            raise PurePhaseBulkMismatchError(
                f'MAGEMin ran a different bulk than requested: SYS row '
                f'{sys_name}={got:.6f} vs requested {want:.6f} '
                f'(tol {_MAGEMIN_BULK_ECHO_TOL:g}); upstream ignores --Bulk '
                'when its first component is 0 (KLB1 fallback)'
            )


def _fold_ferric_split_into_feo_total(
    composition: Mapping[str, float],
    *,
    moles: bool,
) -> Mapping[str, float]:
    """Fold a positive Fe2O3 split onto FeO. Absent Fe2O3 is unchanged.

    Premise: one Fe2O3 formula holds two Fe atoms. The mole identity is
    owned by ``feot_equivalent_moles``:
        n(FeO)_new = n(FeO) + 2 * n(Fe2O3).
    The mass identity is owned by ``total_fe``:
        m(FeO)_new = m(FeO) + m(Fe2O3) * (2 * M_FeO / M_Fe2O3).
    Unit check: 1 mol Fe2O3 (159.687 g) becomes 2 mol FeO (143.688 g).
    The 15.999 g excess O is not kept on Fe2O3; the FeO_T peel then
    provisions qfm buffer O from the combined FeO inventory.
    Limiting case: Fe2O3 <= 0 leaves the mapping object unchanged.
    """
    _feo, fe2o3 = iron_oxide_values(composition)
    if fe2o3 <= 0.0:
        return composition
    folded = {
        str(name): value
        for name, value in composition.items()
        if str(name) != 'Fe2O3'
    }
    folded['FeO'] = (
        feot_equivalent_moles(composition) if moles else total_fe(composition)
    )
    return folded


def _liquidus_inputs_on_feo_total_iron_basis(
    *,
    composition_kg: Optional[Mapping[str, float]],
    composition_mol: Optional[Mapping[str, float]],
    composition_mol_by_account: Optional[Mapping[str, Mapping[str, float]]],
) -> tuple[
    Optional[Mapping[str, float]],
    Optional[Mapping[str, float]],
    Optional[Mapping[str, Mapping[str, float]]],
]:
    """Present imposed-fO2 liquidus iron as FeO_T.

    ``_build_db_bulk_projection`` peels buffer O from FeO only while Fe2O3
    is absent, because an explicit ferric analysis is a closed oxygen budget.
    A ledger redox split writes trace Fe2O3 into an FeO_T melt and that guard
    then drops buffer O to the ferric excess. The qfm buffer does not
    participate, native fO2 misses the request, and the freeze gate holds
    the last honoured curve. Direct ``equilibrate`` keeps the closed-budget
    rule. Only the cleaned-melt account is the liquidus bulk.
    """
    kg = (
        None if composition_kg is None
        else _fold_ferric_split_into_feo_total(composition_kg, moles=False)
    )
    mol = (
        None if composition_mol is None
        else _fold_ferric_split_into_feo_total(composition_mol, moles=True)
    )
    if composition_mol_by_account is None:
        return kg, mol, None
    accounts = dict(composition_mol_by_account)
    melt = accounts.get(CLEANED_MELT_ACCOUNT)
    if isinstance(melt, Mapping):
        accounts[CLEANED_MELT_ACCOUNT] = _fold_ferric_split_into_feo_total(
            melt, moles=True,
        )
    return kg, mol, accounts


@dataclass(frozen=True)
class MAGEMinDomainIdentity:
    """Structured reuse identity for the evaluated MAGEMin bulk."""

    silica_verdict: str
    projection_threshold_verdict: str
    certified_band: Tuple[float, float] | None
    refusal_reason: str | None

    @staticmethod
    def refusal_code_for(reason: str | None) -> str | None:
        """Amounts describe the bulk, not a change of domain verdict."""
        return reason.partition(':')[0] if isinstance(reason, str) else None

    @property
    def refusal_code(self) -> str | None:
        return self.refusal_code_for(self.refusal_reason)

    @property
    def reusable(self) -> bool:
        return (
            self.silica_verdict in {'in_band', 'extrapolated'}
            and self.projection_threshold_verdict in {'clear', 'refused'}
            and (
                self.silica_verdict != 'extrapolated'
                or self.certified_band is not None
            )
        )

    @property
    def extrapolated_with_clear_projection(self) -> bool:
        return (
            self.silica_verdict == 'extrapolated'
            and self.projection_threshold_verdict == 'clear'
            and self.certified_band is not None
        )

    def matches(self, other: object) -> bool:
        return (
            isinstance(other, MAGEMinDomainIdentity)
            and self.reusable
            and other.reusable
            and self.silica_verdict == other.silica_verdict
            and self.projection_threshold_verdict
            == other.projection_threshold_verdict
            and self.certified_band == other.certified_band
            and self.refusal_code == other.refusal_code
        )

    def permits_clear_row_pin_advance_from(self, previous: object) -> bool:
        """Allow a validation row to keep its first clear liquidus this hour.

        A sampled validation row may cross clear domain verdicts during its
        redox substeps. Reusing the first clear liquidus avoids resolving
        authority again for each substep; ordinary reads still require an
        exact identity match.
        """

        return (
            isinstance(previous, MAGEMinDomainIdentity)
            and self.reusable
            and previous.reusable
            and self.projection_threshold_verdict == 'clear'
            and previous.projection_threshold_verdict == 'clear'
        )


def magemin_domain_identity_from_evaluated_bulk(
    evaluated_bulk: Mapping[str, Any] | None,
    *,
    projection_threshold_verdict: str = 'clear',
    refusal_reason: str | None = None,
    domain_verdict: tuple[bool, str | None] | None = None,
) -> tuple[MAGEMinDomainIdentity, Dict[str, object] | None]:
    """Classify one already-evaluated bulk without projecting it again."""

    from engines.magemin.domain import MAGEMinDomainGate

    if evaluated_bulk is None:
        verdict = 'refused' if refusal_reason else 'unknown'
        return (
            MAGEMinDomainIdentity(
                verdict,
                projection_threshold_verdict,
                None,
                refusal_reason,
            ),
            None,
        )

    if domain_verdict is None:
        valid, _warnings, gate_reason = (
            MAGEMinDomainGate.validate_with_reason(evaluated_bulk)
        )
    else:
        valid, gate_reason = domain_verdict
    diagnostic = MAGEMinDomainGate.silica_extrapolation_diagnostic(
        evaluated_bulk
    )
    if diagnostic is not None:
        silica_verdict = 'extrapolated'
        raw_band = (diagnostic.get('certified_band') or {}).get(
            'sio2_wt_pct'
        )
        certified_band = (
            (float(raw_band[0]), float(raw_band[1]))
            if isinstance(raw_band, (list, tuple)) and len(raw_band) == 2
            else None
        )
    elif valid:
        silica_verdict = 'in_band'
        certified_band = None
    else:
        silica_verdict = 'refused'
        certified_band = None
    return (
        MAGEMinDomainIdentity(
            silica_verdict,
            projection_threshold_verdict,
            certified_band,
            refusal_reason or gate_reason,
        ),
        diagnostic,
    )


_MAGEMIN_ENGINE_INPUT_BASIS: Tuple[str, ...] = tuple(dict.fromkeys((
    *OXIDE_SPECIES,
    'FeOt',
    'O',
    'H2O',
    'S',
)))


def _evaluated_magemin_oxide_bulk(
    bulk: Mapping[str, Any],
    database: str,
    *,
    species_formula_registry: Optional[Mapping[str, Any]] = None,
    composition_mol_by_account: bool = False,
    fold_ferric_split: bool = True,
) -> Dict[str, float] | None:
    """Return the exact oxide bulk evaluated by MAGEMin without the engine."""

    if composition_mol_by_account:
        if fold_ferric_split:
            _kg, _mol, accounts = _liquidus_inputs_on_feo_total_iron_basis(
                composition_kg=None,
                composition_mol=None,
                composition_mol_by_account=bulk,
            )
        else:
            accounts = bulk
        if accounts is None:
            return None
        melt_moles = accounts.get(CLEANED_MELT_ACCOUNT)
        if not isinstance(melt_moles, Mapping):
            return None
        source_projection = project_melt_to_oxide_projection(
            composition_kg=None,
            composition_mol=melt_moles,
            oxide_basis=_MAGEMIN_ENGINE_INPUT_BASIS,
            species_formula_registry=species_formula_registry,
        )
        oxide_bulk = source_projection.oxide_wt_pct
    else:
        oxide_bulk = bulk

    backend = MAGEMinBackend()
    bulk_projection = backend._build_db_bulk_projection(
        oxide_bulk,
        database=database,
    )
    evaluated_oxides = backend._domain_gate_oxide_composition(
        bulk_projection.composition_wt_pct
    )
    evaluated_projection = project_melt_to_oxide_projection(
        composition_kg=evaluated_oxides,
        composition_mol=None,
        oxide_basis=_MAGEMIN_ENGINE_INPUT_BASIS,
        species_formula_registry=species_formula_registry,
    )
    return dict(evaluated_projection.oxide_wt_pct)


def evaluated_silica_verdict(
    bulk: Mapping[str, Any],
    database: str,
    *,
    species_formula_registry: Optional[Mapping[str, Any]] = None,
    composition_mol_by_account: bool = False,
) -> Dict[str, object] | None:
    """Classify the liquidus-finder bulk after its ferric iron fold.

    This pure projection does not initialize or call the engine.
    """
    from engines.magemin.domain import MAGEMinDomainGate

    evaluated_bulk = _evaluated_magemin_oxide_bulk(
        bulk,
        database,
        species_formula_registry=species_formula_registry,
        composition_mol_by_account=composition_mol_by_account,
    )
    if evaluated_bulk is None:
        return None
    return MAGEMinDomainGate.silica_extrapolation_diagnostic(evaluated_bulk)


def evaluated_magemin_domain_identity(
    bulk: Mapping[str, Any],
    database: str,
    *,
    species_formula_registry: Optional[Mapping[str, Any]] = None,
    composition_mol_by_account: bool = False,
    fold_ferric_split: bool = True,
    projection_threshold_verdict: str = 'clear',
    refusal_reason: str | None = None,
    domain_verdict: tuple[bool, str | None] | None = None,
) -> tuple[MAGEMinDomainIdentity, Dict[str, object] | None]:
    """Evaluate and classify a bulk once for MAGEMin reuse decisions."""

    try:
        evaluated_bulk = _evaluated_magemin_oxide_bulk(
            bulk,
            database,
            species_formula_registry=species_formula_registry,
            composition_mol_by_account=composition_mol_by_account,
            fold_ferric_split=fold_ferric_split,
        )
    except MeltCompositionError as exc:
        return magemin_domain_identity_from_evaluated_bulk(
            None,
            projection_threshold_verdict=projection_threshold_verdict,
            refusal_reason=refusal_reason or str(exc),
            domain_verdict=domain_verdict,
        )
    return magemin_domain_identity_from_evaluated_bulk(
        evaluated_bulk,
        projection_threshold_verdict=projection_threshold_verdict,
        refusal_reason=refusal_reason,
        domain_verdict=domain_verdict,
    )


class MAGEMinBackend(MeltBackend, RealBackendAuthority):
    """
    MAGEMin silicate phase equilibrium adapter.

    Configuration (all optional):
        binary_path:       explicit path to the MAGEMin binary.  If
                           omitted, the adapter probes ``engines/magemin``
                           and then ``PATH``.
        database:          MAGEMin internal database identifier (e.g.
                           ``'ig'`` for the igneous database).  Defaults
                           to ``'ig'``.
        python_bridge:     ``'subprocess'``, ``'pymagemin'``, ``'ctypes'``
                           or ``'julia'``.  Defaults to the compiled
                           ``MAGEMin`` binary over a subprocess. Optional
                           Python/Julia bridges are opt-in only.
    """

    real_backend_family = RealBackendFamily.MAGEMIN
    _DEFAULT_DATABASE = DEFAULT_MAGEMIN_DATABASE

    name = 'magemin'

    def __init__(self) -> None:
        self._available: bool = False
        self._config: Dict[str, Any] = {}
        self._database: str = self._DEFAULT_DATABASE
        # 'subprocess' | 'pymagemin' | 'ctypes' | 'julia'
        self._bridge: Optional[str] = None
        self._magemin_module: Optional[Any] = None
        self._binary_path: Optional[Path] = None
        self._warnings: List[str] = []
        self._last_error: Optional[str] = None
        self._subprocess_pool: Optional[EngineWorkerPool] = None
        # The worker reports READY before the binary exists. The first pool
        # job is that launch. close() clears it with the pool.
        self._magemin_pool_job_admitted: bool = False

    # ------------------------------------------------------------------
    # MeltBackend interface
    # ------------------------------------------------------------------

    def initialize(self, config: dict) -> bool:
        """
        Detect MAGEMin and stash configuration.

        Returns True if the compiled MAGEMin binary is present.  The
        binary is always usable through the ``subprocess`` bridge.  The
        ``pymagemin`` / ``ctypes`` / ``julia`` bridges are opt-in via
        ``python_bridge``.  A missing binary leaves ``is_available()``
        False so the simulator can route around it.
        """
        self.close()
        self._available = False
        self._warnings = []
        self._last_error = None
        self._config = dict(config or {})

        self._database = str(
            self._config.get('database') or self._DEFAULT_DATABASE
        )

        binary_path = self._resolve_binary_path()
        if binary_path is None:
            self._warn(
                'MAGEMin binary not found in engines/magemin or PATH; '
                'backend disabled'
            )
            return False
        self._binary_path = binary_path

        bridge, module = self._import_magemin_bridge(
            requested=self._config.get('python_bridge'))
        if bridge is None:
            # Should not happen: _import_magemin_bridge always returns the
            # subprocess bridge when a binary was located.  Guard anyway.
            self._warn(
                'MAGEMin binary located but no usable bridge resolved; '
                'backend disabled'
            )
            return False
        self._bridge = bridge
        self._magemin_module = module  # None for the subprocess bridge

        if bridge == 'subprocess' and self._config.get('warm_worker', True):
            diagnostic_path = Path(
                tempfile.gettempdir(),
                'regolith-pyrolysis-simulator',
                'magemin-diagnostics.log',
            )
            raw_warm_timeout_s = self._config.get(
                'warm_call_timeout_s', MAGEMIN_WARM_CALL_TIMEOUT_S
            )
            raw_pool_size = self._config.get('warm_pool_size', 1)
            raw_startup_timeout_s = self._config.get(
                'worker_startup_timeout_s', 30.0
            )
            for field_name, value in (
                ('warm_call_timeout_s', raw_warm_timeout_s),
                ('warm_pool_size', raw_pool_size),
                ('worker_startup_timeout_s', raw_startup_timeout_s),
            ):
                if not is_declared_real_scalar(value, allow_numeric_str=True):
                    raise ValueError(f'MAGEMin {field_name} must be numeric')
            warm_timeout_s = float(raw_warm_timeout_s)
            pool_size = int(raw_pool_size)
            startup_timeout_s = float(raw_startup_timeout_s)
            if not math.isfinite(warm_timeout_s) or warm_timeout_s <= 0.0:
                raise ValueError(
                    'MAGEMin warm_call_timeout_s must be finite and positive'
                )
            if (
                not math.isfinite(startup_timeout_s)
                or startup_timeout_s <= 0.0
            ):
                raise ValueError(
                    'MAGEMin worker_startup_timeout_s must be finite and positive'
                )
            if pool_size <= 0:
                raise ValueError('MAGEMin warm_pool_size must be positive')
            worker_config = copy.deepcopy(self._config)

            def worker_factory(index: int) -> WarmEngineWorker:
                return WarmEngineWorker(
                    name=f'MAGEMin subprocess pool slot {index}',
                    bootstrap=_bootstrap_magemin_subprocess_worker,
                    handler=_handle_magemin_subprocess_request,
                    bootstrap_args=(
                        str(binary_path.resolve()),
                        self._database,
                        worker_config,
                    ),
                    startup_timeout_s=startup_timeout_s,
                    call_timeout_s=warm_timeout_s,
                    diagnostic_log_path=diagnostic_path.with_name(
                        f'{diagnostic_path.stem}-{index}{diagnostic_path.suffix}'
                    ),
                )
            try:
                self._subprocess_pool = EngineWorkerPool(
                    worker_factory,
                    size=pool_size,
                )
            except EngineWorkerRemoteError as exc:
                self._warn(
                    'MAGEMin warm pool failed to initialize: '
                    f'{exc.detail}'
                )
                self._subprocess_pool = None
                return False

        self._available = True
        return True

    def close(self) -> None:
        pool = self._subprocess_pool
        self._subprocess_pool = None
        self._magemin_pool_job_admitted = False
        self._available = False
        if pool is not None:
            pool.close(cancel_pending=True)

    def is_available(self) -> bool:
        return self._available

    def _effective_worker_configuration(
        self,
    ) -> tuple[str, Mapping[str, Any]]:
        """Return the database and configuration used by the active bridge."""
        pool = self._subprocess_pool
        if self._bridge == 'subprocess' and pool is not None and pool.workers:
            bootstrap_args = pool.workers[0]._bootstrap_args
            return str(bootstrap_args[1]), bootstrap_args[2]
        return self._database, self._config

    def _effective_database(self) -> str:
        """Return the database used by both parent projection and worker calls."""
        return self._effective_worker_configuration()[0]

    def _effective_fO2_buffer(self) -> str:
        configured = self._effective_worker_configuration()[1].get('fO2_buffer')
        if configured is None:
            return DEFAULT_MAGEMIN_FO2_BUFFER
        name = str(configured).lower().strip()
        return name if name in self._BUFFER_CHOICES else DEFAULT_MAGEMIN_FO2_BUFFER

    def get_vapor_species(self) -> List[str]:
        # MAGEMin does not compute vapor speciation.  Returning an empty
        # list signals the simulator's router not to ask this backend
        # for vapor pressures.
        return []

    def capabilities(self) -> Dict[str, bool]:
        caps = dict(DEFAULT_BACKEND_CAPABILITIES)  # silicate_melt=True default
        # All other flags are False by default; reassert for clarity.
        caps['gas_volatiles'] = False
        caps['salt_phase'] = False
        caps['sulfide_matte'] = False
        caps['metal_alloy'] = False
        return caps

    def ledger_account_policies(self) -> tuple[Any, ...]:
        """
        MAGEMin requires no AtomLedger account policy.

        MAGEMin is shadow / diagnostic: it cross-checks alphaMELTS on
        liquidus and modal predictions but never emits a
        ledger-authoritative transition (binding spec §3; promotion is
        gated by ``MAGEMIN-SHADOW-PARITY`` and even then alphaMELTS keeps
        authority).  Returning an empty tuple keeps the layered-ABC
        contract explicit (same posture as
        ``AlphaMELTSBackend.ledger_account_policies``).
        """
        return ()

    def equilibrate(
        self,
        temperature_C: float,
        composition_kg: Optional[Dict[str, float]] = None,
        fO2_log: float = -9.0,
        pressure_bar: float = 1e-6,
        *,
        composition_mol: Optional[Dict[str, float]] = None,
        composition_mol_by_account: Optional[
            Mapping[str, Mapping[str, float]]
        ] = None,
        species_formula_registry: Optional[Mapping[str, Any]] = None,
        call_timeout_s: Optional[float] = None,
        projected_oxide_wt_pct: Optional[Mapping[str, float]] = None,
        native_activity_formula: Optional[str] = None,
    ) -> EquilibriumResult:
        """Minimize Gibbs energy via MAGEMin.

        Conforms to the layered ``MeltBackend`` ABC: when
        ``composition_mol_by_account`` is supplied, only the
        ``process.cleaned_melt`` account is consumed — gas, metal, salt,
        sulfide and halide accounts are filtered out before the library is
        called (binding spec §7). Populates ``phases_present``,
        ``phase_masses_kg``, ``liquid_fraction``, and
        ``liquid_composition_wt_pct``.

        ``EquilibriumResult.ledger_transition`` is left ``None``: MAGEMin
        holds no ``AtomLedger`` authority. Because this method still
        populates ``phase_masses_kg`` with a phase assemblage, a result
        from this adapter is **not** safe to feed through
        ``simulator/core.py::_get_equilibrium`` as the active backend —
        that path rejects a populated phase result with no ledger
        transition and fails closed (see the module "Authority posture"
        note). The result is only meaningful to a shadow comparator.

        Every returned non-success result has a matching ``backend_status``
        and a typed ``backend_status_reason``. The return boundary marks any
        missed typed failure so it remains visible without raising.
        """
        return _normalize_magemin_equilibrium_result(
            self._equilibrate_body(
                temperature_C,
                composition_kg,
                fO2_log,
                pressure_bar,
                composition_mol=composition_mol,
                composition_mol_by_account=composition_mol_by_account,
                species_formula_registry=species_formula_registry,
                call_timeout_s=call_timeout_s,
                projected_oxide_wt_pct=projected_oxide_wt_pct,
                native_activity_formula=native_activity_formula,
            )
        )

    def _equilibrate_body(
        self,
        temperature_C: float,
        composition_kg: Optional[Dict[str, float]] = None,
        fO2_log: float = -9.0,
        pressure_bar: float = 1e-6,
        *,
        composition_mol: Optional[Dict[str, float]] = None,
        composition_mol_by_account: Optional[
            Mapping[str, Mapping[str, float]]
        ] = None,
        species_formula_registry: Optional[Mapping[str, Any]] = None,
        call_timeout_s: Optional[float] = None,
        projected_oxide_wt_pct: Optional[Mapping[str, float]] = None,
        native_activity_formula: Optional[str] = None,
    ) -> EquilibriumResult:
        """Implementation behind the public typed-result boundary."""
        requested_temperature_C = temperature_C
        requested_pressure_bar = pressure_bar
        requested_fO2_log = fO2_log

        def typed_failure_result(
            result: EquilibriumResult,
            *,
            reason: str,
        ) -> EquilibriumResult:
            if result.status == 'ok' or not reason.strip():
                raise ValueError(
                    'MAGEMin failure results require a non-empty typed reason'
                )
            diagnostics = dict(result.diagnostics)
            diagnostics.update({
                'backend_status': result.status,
                'backend_status_reason': reason,
            })
            result.diagnostics = diagnostics
            return result

        try:
            temperature_C, pressure_bar, fO2_log, call_timeout_s = (
                _admit_magemin_call_scalars(
                    temperature_C,
                    pressure_bar,
                    fO2_log,
                    call_timeout_s,
                )
            )
        except _MAGEMinDeclaredInputError as exc:
            message = f'MAGEMin equilibrate failed: {exc}'
            return typed_failure_result(EquilibriumResult(
                temperature_C=requested_temperature_C,
                pressure_bar=requested_pressure_bar,
                fO2_log=requested_fO2_log,
                status='refused',
                warnings=[message],
                diagnostics={
                    'backend_failure_exception': exc.exception_type,
                    'backend_failure_message': exc.engine_message,
                    'reason': 'invalid_input',
                },
            ), reason='invalid_input')

        prior_warnings: List[str] = []
        dropped_accounts: List[str] = []
        dropped_account_species: Dict[str, Tuple[str, ...]] = {}
        if projected_oxide_wt_pct is not None:
            # Explicit solve of an already-folded ig bulk. These wt% values
            # are the post-drop vector and are not rescaled to 100: that is
            # the bulk the pre-refusal liquidus search sent to the binary.
            # equilibrate() without this argument still refuses the original
            # bulk and does not call MAGEMin.
            comp_wt = {
                str(name): float(value)
                for name, value in projected_oxide_wt_pct.items()
                if float(value) > 0.0
            }
            projection = MeltOxideProjection(
                oxide_wt_pct=dict(comp_wt),
                dropped_mass_kg_by_species={},
            )
            projection_diagnostics = projection_diagnostics_for_melt_input(
                backend='MAGEMin',
                projection=projection,
                composition_kg=comp_wt,
                composition_mol=None,
                oxide_basis=self._MAGEMIN_INPUT_BASIS,
                species_formula_registry=species_formula_registry,
            )
        else:
            if composition_mol_by_account is not None:
                dropped_account_species = _dropped_account_species(
                    composition_mol_by_account
                )
                melt_mol, dropped_accounts = split_cleaned_melt_account(
                    composition_mol_by_account)
                for account in dropped_accounts:
                    prior_warnings.append(
                        'MAGEMin is silicate-only; ignored non-melt ledger '
                        f'account {account}'
                    )
                # The cleaned-melt account is the canonical input; it
                # overrides any composition_mol passed alongside it.
                composition_mol = melt_mol

            projection = project_melt_to_oxide_projection(
                composition_kg=composition_kg,
                composition_mol=composition_mol,
                oxide_basis=self._MAGEMIN_INPUT_BASIS,
                species_formula_registry=species_formula_registry,
            )
            comp_wt = projection.oxide_wt_pct
            prior_warnings.extend(projection.warnings)
            projection_diagnostics = projection_diagnostics_for_melt_input(
                backend='MAGEMin',
                projection=projection,
                composition_kg=composition_kg,
                composition_mol=composition_mol,
                oxide_basis=self._MAGEMIN_INPUT_BASIS,
                species_formula_registry=species_formula_registry,
                dropped_accounts=dropped_accounts,
                dropped_account_species=dropped_account_species,
            )
        domain_source_projection = projection
        if projected_oxide_wt_pct is not None and (
            composition_kg is not None
            or composition_mol is not None
            or composition_mol_by_account is not None
        ):
            domain_source_mol = composition_mol
            if composition_mol_by_account is not None:
                domain_source_mol, _ = split_cleaned_melt_account(
                    composition_mol_by_account
                )
            domain_source_projection = project_melt_to_oxide_projection(
                composition_kg=composition_kg,
                composition_mol=domain_source_mol,
                oxide_basis=self._MAGEMIN_INPUT_BASIS,
                species_formula_registry=species_formula_registry,
            )

        (
            bulk_projection,
            domain_verdict,
            domain_projection,
            projection_threshold_reason,
        ) = (
            self._submitted_bulk_and_domain_verdict(
                domain_source_projection,
                species_formula_registry=species_formula_registry,
                submitted_oxide_wt_pct=(
                    comp_wt if projected_oxide_wt_pct is not None else None
                ),
                refuse_source=(
                    bool(dropped_accounts) or bool(dropped_account_species)
                ),
            )
        )

        domain_valid, domain_warnings, domain_reason = domain_verdict
        domain_identity, evaluated_silica_diagnostic = (
            magemin_domain_identity_from_evaluated_bulk(
                None if domain_projection is None
                else domain_projection.oxide_wt_pct,
                projection_threshold_verdict=(
                    'refused' if projection_threshold_reason else 'clear'
                ),
                refusal_reason=projection_threshold_reason or domain_reason,
                domain_verdict=(domain_valid, domain_reason),
            )
        )
        domain_diagnostics = dict(evaluated_silica_diagnostic or {})
        domain_diagnostics['projection_threshold_verdict'] = (
            domain_identity.projection_threshold_verdict
        )
        if projection_threshold_reason is not None:
            domain_diagnostics['projection_threshold_reason'] = (
                projection_threshold_reason
            )
        projection_diagnostics.update(domain_diagnostics)

        if (
            projection.dropped_mass_kg_by_species
            or dropped_accounts
            or dropped_account_species
        ):
            diagnostics = dict(projection_diagnostics)
            _valid, _domain_warnings, projection_reason = domain_verdict
            diagnostics['backend_status_reason'] = (
                projection_reason
                or OutOfDomainReason.FORBIDDEN_SPECIES.value
            )
            return typed_failure_result(EquilibriumResult(
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                status='out_of_domain',
                warnings=[
                    *prior_warnings,
                    'MAGEMin refused projected/dropped non-basis melt input',
                ],
                diagnostics=diagnostics,
            ), reason=(
                projection_reason or OutOfDomainReason.FORBIDDEN_SPECIES.value
            ))
        if not comp_wt:
            # No oxide species in MAGEMin's basis after the account split.
            _valid, domain_warnings, domain_reason = domain_verdict
            if (
                composition_mol_by_account is None
                and domain_reason == 'major_sum'
            ):
                domain_warnings = []
                refusal_reason = (
                    'missing_input'
                    if composition_kg is None
                    else OutOfDomainReason.INVALID_INPUT.value
                )
            else:
                refusal_reason = (
                    domain_reason or OutOfDomainReason.INVALID_INPUT.value
                )
            empty_diagnostics = dict(projection_diagnostics)
            empty_diagnostics['backend_status_reason'] = refusal_reason
            return typed_failure_result(EquilibriumResult(
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                status='out_of_domain',
                warnings=[
                    *prior_warnings,
                    *domain_warnings,
                    'MAGEMin received empty melt composition; returning empty '
                    'equilibrium result',
                ],
                diagnostics=empty_diagnostics,
            ), reason=refusal_reason)

        if bulk_projection is None:
            _valid, domain_warnings, domain_reason = domain_verdict
            message = (
                domain_warnings[0]
                if domain_warnings
                else 'MAGEMin bulk projection produced no submitted bulk'
            )
            self._last_error = message
            # The domain helper classifies both projection and input failures.
            # Keep its typed refusal reason at this boundary.
            failure_reason = domain_reason or OutOfDomainReason.OUT_OF_DOMAIN.value
            diagnostics = dict(projection_diagnostics)
            diagnostics.update({
                'backend_status': 'out_of_domain',
                'backend_status_reason': failure_reason,
            })
            return typed_failure_result(EquilibriumResult(
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                status='out_of_domain',
                warnings=[*prior_warnings, *domain_warnings],
                diagnostics=diagnostics,
            ), reason=failure_reason)

        result_diagnostics = projection_diagnostics_for_melt_input(
            backend='MAGEMin',
            projection=projection,
            composition_kg=composition_kg,
            composition_mol=composition_mol,
            oxide_basis=self._MAGEMIN_INPUT_BASIS,
            species_formula_registry=species_formula_registry,
            dropped_accounts=dropped_accounts,
            dropped_account_species=dropped_account_species,
            extra_projection_details=_magemin_bulk_projection_details(
                bulk_projection
            ),
        )
        result_diagnostics.update(domain_diagnostics)
        if bulk_projection.dropped_components:
            # A result for a different (projected) bulk is not a result for
            # this one. Do not call MAGEMin on the truncated vector.
            diagnostics = dict(result_diagnostics)
            diagnostics['backend_status'] = 'out_of_domain'
            diagnostics['backend_status_reason'] = COMPOSITION_PROJECTED
            dropped = ', '.join(bulk_projection.dropped_components)
            return typed_failure_result(EquilibriumResult(
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                status='out_of_domain',
                warnings=[
                    *prior_warnings,
                    *bulk_projection.warnings,
                    'MAGEMin refused projected composition; dropped '
                    f'components have no documented ig endmember: {dropped}',
                ],
                diagnostics=diagnostics,
            ), reason=COMPOSITION_PROJECTED)

        domain_valid, domain_warnings, domain_reason = domain_verdict
        if not domain_valid:
            diagnostics = dict(result_diagnostics)
            diagnostics.update({
                'backend_status': 'out_of_domain',
                'backend_status_reason': domain_reason,
            })
            return typed_failure_result(EquilibriumResult(
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                status='out_of_domain',
                warnings=[*prior_warnings, *domain_warnings],
                diagnostics=diagnostics,
            ), reason=domain_reason or 'out_of_domain')

        for warning in domain_warnings:
            if warning not in prior_warnings:
                prior_warnings.append(warning)

        # Apply the gate before availability so out-of-domain bulks receive
        # the same typed answer whether or not the binary is installed.
        if not self._available or self._bridge is None:
            diagnostics = dict(result_diagnostics)
            diagnostics.update({
                'backend_status': 'unavailable',
                'backend_failure_disposition': 'environment',
            })
            unavailable_reason = (
                'missing_binary'
                if self._binary_path is None
                else 'magemin_engine_worker_unavailable'
            )
            return typed_failure_result(EquilibriumResult(
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                status='unavailable',
                warnings=[*prior_warnings, 'MAGEMin backend not initialized'],
                diagnostics=diagnostics,
            ), reason=unavailable_reason)

        try:
            raw = self._call_magemin(
                bulk_projection=bulk_projection,
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                call_timeout_s=call_timeout_s,
                capture_native_activities=native_activity_formula is not None,
                composition_mol=composition_mol,
            )
        except EngineWorkerTimeout:
            # A hang is a control-plane event, not an equilibrium refusal.
            # The pool has already killed the slot; preserve the typed signal
            # so the caller can retry while the next call respawns it.
            raise
        except _MAGEMinEngineCallError as exc:
            # MAGEMin is present but the minimisation did not produce a
            # usable result.
            message = f'MAGEMin equilibrate failed: {exc}'
            self._last_error = message
            failure_status = (
                'refused'
                if isinstance(exc, _MAGEMinDeclaredInputError)
                else 'not_converged'
            )
            failure_diagnostics = dict(result_diagnostics)
            failure_diagnostics.update({
                'backend_failure_exception': exc.exception_type,
                'backend_failure_message': exc.engine_message,
            })
            if isinstance(exc, _MAGEMinDeclaredInputError):
                failure_reason = 'invalid_input'
            else:
                default_failure_reason = (
                    'magemin_engine_worker_unavailable'
                    if (
                        isinstance(exc, _MAGEMinEngineLifecycleError)
                        or exc.failure_disposition == 'environment'
                    )
                    else 'engine_crash'
                )
                failure_reason = _MAGEMIN_FAILURE_REASON_BY_EXCEPTION.get(
                    exc.exception_type,
                    default_failure_reason,
                )
            if exc.failure_disposition is not None:
                failure_diagnostics['backend_failure_disposition'] = (
                    exc.failure_disposition
                )
            if isinstance(exc, _MAGEMinDeclaredInputError):
                failure_diagnostics['reason'] = 'invalid_input'
            return typed_failure_result(EquilibriumResult(
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                status=failure_status,
                warnings=[*prior_warnings, *bulk_projection.warnings, message],
                diagnostics=failure_diagnostics,
            ), reason=failure_reason)

        # ledger_transition is left None: MAGEMin holds no AtomLedger
        # authority.  _populate_result fills phase_masses_kg, so a result
        # from this adapter fails closed if routed through
        # core.py::_get_equilibrium as the active backend (see the module
        # "Authority posture" note) — it is only valid for a shadow
        # comparator.
        all_warnings = [*prior_warnings, *bulk_projection.warnings]
        result_status = 'ok'
        result_fO2_log = fO2_log
        result_diagnostics = dict(result_diagnostics)
        mode_token_notices = (
            raw.get('mode_token_notices')
            if isinstance(raw, Mapping)
            else None
        )
        if isinstance(mode_token_notices, (list, tuple)):
            typed_notices = [
                dict(notice)
                for notice in mode_token_notices
                if isinstance(notice, Mapping)
            ]
            if typed_notices:
                result_diagnostics['magemin_mode_token_notices'] = (
                    typed_notices
                )
        converged = (
            raw.get('converged')
            if isinstance(raw, Mapping)
            else getattr(raw, 'converged', None)
        )
        if converged is not None and not bool(converged):
            message = (
                'MAGEMin bridge reported converged=False; refusing '
                'provisional phase rows'
            )
            result_diagnostics.update({
                'backend_status': 'not_converged',
                'backend_status_reason': 'negative_convergence_evidence',
            })
            return typed_failure_result(EquilibriumResult(
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                status='not_converged',
                warnings=[*all_warnings, message],
                diagnostics=result_diagnostics,
            ), reason='negative_convergence_evidence')
        mode_deficit = (
            raw.get('mode_vector_mass_deficit')
            if isinstance(raw, Mapping)
            else None
        )
        if not (isinstance(raw, Mapping) and 'operating_point_diagnostics' in raw):
            # MAGEMin_C's stable-system fO2 is already log10(fO2/bar),
            # dump_function.c:127; ph is its stable phase-name list.
            read = (
                raw.get if isinstance(raw, Mapping)
                else lambda key: getattr(raw, key, None)
            )
            phase_names = read('ph')
            buffer_present = phase_names is not None and any(
                name in self._BUFFER_CHOICES for name in phase_names
            )
            # A deficient Mode vector cannot establish a successful solve.
            # If it reports a buffer phase, preserve the more specific native
            # fO2 readback/clamp failure even for a bulk with no redox carrier.
            check_reported_buffer = (
                isinstance(mode_deficit, Mapping) and buffer_present
            )
            operating_point = self._fo2_operating_point(
                fO2_log, read('fO2'),
                buffer_present,
                database=bulk_projection.database,
                bulk_components=(
                    None
                    if check_reported_buffer
                    else bulk_projection.composition_wt_pct
                ),
            )
        else:
            operating_point = raw['operating_point_diagnostics']
        if isinstance(raw, dict):
            buffer_warnings = raw.get('buffer_warnings') or []
            for line in buffer_warnings:
                if line not in all_warnings:
                    all_warnings.append(line)
        result_diagnostics.update(operating_point)
        result_fO2_log = operating_point.get('solved_fO2_log')
        operating_status = operating_point.get('backend_status')
        if operating_status not in (None, 'ok'):
            result_status = str(operating_status)
        if operating_point.get('authoritative_for_requested_conditions') is False:
            all_warnings.append(str(operating_point['fO2_control_notice']))
        if isinstance(raw, Mapping):
            if isinstance(mode_deficit, Mapping):
                mode_sum = float(mode_deficit['mode_sum'])
                deficit = float(mode_deficit['deficit'])
                mode_failure_reason = (
                    result_diagnostics.get('backend_status_reason')
                    if result_status != 'ok'
                    else MAGEMIN_MODE_VECTOR_MASS_DEFICIT
                )
                # Keep an earlier, more specific solver/control failure as
                # the result. The Mode-vector deficit is additional evidence,
                # and the gate consumer decides whether that combination can
                # hold a prior curve or use its first-call floor.
                if result_status == 'ok':
                    result_status = 'out_of_domain'
                    result_diagnostics.update({
                        'backend_status': result_status,
                        'backend_status_reason': MAGEMIN_MODE_VECTOR_MASS_DEFICIT,
                    })
                result_diagnostics.update({
                    MAGEMIN_MODE_VECTOR_MASS_DEFICIT: True,
                    'magemin_mode_vector_raw_sum': mode_sum,
                    'magemin_mode_vector_deficit': deficit,
                    'magemin_mode_vector_input_components': {
                        str(name): float(value)
                        for name, value in sorted(
                            bulk_projection.composition_wt_pct.items()
                        )
                    },
                    # The compact --Verb=0 row reports phase masses, not
                    # phase compositions, so component-level absence cannot
                    # be determined from this output.
                    'magemin_mode_vector_unrepresented_input_components': None,
                    'magemin_mode_vector_unrepresented_components_determined': (
                        False
                    ),
                })
                if 'reported_mode_vector' in mode_deficit:
                    result_diagnostics['magemin_reported_mode_vector'] = (
                        mode_deficit['reported_mode_vector']
                    )
                message = (
                    'MAGEMin returned an incomplete Mode vector; '
                    f'mass deficit={deficit:.9g}'
                )
                return typed_failure_result(EquilibriumResult(
                    temperature_C=temperature_C,
                    pressure_bar=pressure_bar,
                    fO2_log=result_fO2_log,
                    status=result_status,
                    warnings=[*all_warnings, message],
                    diagnostics=result_diagnostics,
                ), reason=(
                    mode_failure_reason or MAGEMIN_MODE_VECTOR_MASS_DEFICIT
                ))
        native_activities: Dict[str, float] = {}
        if native_activity_formula is not None:
            from engines.magemin.domain import MAGEMIN_NATIVE_MELT_ACTIVITIES

            native = raw.get('native_activities') if isinstance(raw, Mapping) else None
            solver_status = raw.get('solver_status') if isinstance(raw, Mapping) else None
            raw_activity = (
                native.get(native_activity_formula)
                if isinstance(native, Mapping)
                else None
            )
            result_diagnostics.update({
                'magemin_native_formula': native_activity_formula,
                'magemin_solver_status': solver_status,
                'magemin_native_phase': (
                    raw.get('native_phase') if isinstance(raw, Mapping) else None
                ),
                'magemin_native_mode': (
                    raw.get('native_mode') if isinstance(raw, Mapping) else None
                ),
                'magemin_iterations': (
                    raw.get('iterations') if isinstance(raw, Mapping) else None
                ),
            })
            try:
                activity_value = float(raw_activity)
            except (TypeError, ValueError, OverflowError):
                activity_value = math.nan
            if (
                native_activity_formula not in MAGEMIN_NATIVE_MELT_ACTIVITIES
                or solver_status not in {0, 1, 2}
                or not math.isfinite(activity_value)
                or activity_value <= 0.0
            ):
                result_diagnostics.update({
                    'backend_status': 'not_converged',
                    'backend_status_reason': 'engine_not_converged',
                    'magemin_native_activity_invalid': True,
                })
                return typed_failure_result(EquilibriumResult(
                    temperature_C=temperature_C,
                    pressure_bar=pressure_bar,
                    fO2_log=result_fO2_log,
                    status='not_converged',
                    warnings=[
                        *all_warnings,
                        'MAGEMin native activity unavailable or solver failed: '
                        f'formula={native_activity_formula}, status={solver_status}, '
                        f'activity={raw_activity!r}',
                    ],
                    diagnostics=result_diagnostics,
                ), reason='engine_not_converged')
            for formula, (field, _polymorph) in MAGEMIN_NATIVE_MELT_ACTIVITIES.items():
                try:
                    value = float(native.get(formula))
                except (TypeError, ValueError, OverflowError):
                    continue
                if math.isfinite(value) and value > 0.0:
                    native_activities[formula] = value
        repair_notices: List[str] = []
        if result_status == 'not_converged':
            return EquilibriumResult(
                temperature_C=temperature_C, pressure_bar=pressure_bar,
                fO2_log=result_fO2_log, status=result_status,
                warnings=all_warnings, diagnostics=result_diagnostics,
            )
        (
            phases_present,
            phase_masses_kg,
            phase_compositions,
            liquid_fraction,
            liquid_composition_wt_pct,
        ) = self._phase_assemblage_payload(
            raw,
            repair_notices=repair_notices,
        )
        all_warnings.extend(repair_notices)
        result = EquilibriumResult(
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=result_fO2_log,
            phases_present=phases_present,
            phase_masses_kg=phase_masses_kg,
            phase_compositions=phase_compositions,
            liquid_fraction=liquid_fraction,
            liquid_composition_wt_pct=liquid_composition_wt_pct,
            activity_coefficients=native_activities,
            status=result_status,
            warnings=all_warnings,
            diagnostics=result_diagnostics,
        )
        if result.status != 'ok':
            return typed_failure_result(
                result,
                reason=result_diagnostics['backend_status_reason'],
            )
        return result

    def find_liquidus_solidus(
        self,
        composition_kg: Optional[Dict[str, float]] = None,
        fO2_log: float = -9.0,
        pressure_bar: float = 1e-6,
        *,
        composition_mol: Optional[Dict[str, float]] = None,
        composition_mol_by_account: Optional[
            Mapping[str, Mapping[str, float]]
        ] = None,
        species_formula_registry: Optional[Mapping[str, Any]] = None,
        min_T_C: float = 400.0,
        max_T_C: float = DEFAULT_LIQUIDUS_FINDER_MAX_T_C,
        scan_step_C: float = 50.0,
        tolerance_C: float = 2.0,
        projected_retry: bool = False,
        projected_oxide_wt_pct: Optional[Mapping[str, float]] = None,
        redox_state: RedoxState | None = None,
    ) -> LiquidusSolidusResult:
        """Find solidus/liquidus by repeated MAGEMin single-point frac_M."""
        fO2_log, redox_state = normalize_redox_state(fO2_log, redox_state)
        sample_warnings: list[str] = []
        renormalised_notices: list[dict] = []
        evaluated_domain_diagnostic: dict[str, object] = {}

        # The opt-in wall limit also counts time waiting for a host slot.
        raw_budget = self._config.get('liquidus_finder_budget_s')
        if raw_budget is None and 'liquidus_finder_budget_s' in self._config:
            return LiquidusSolidusResult(
                status='refused',
                warnings=(
                    'liquidus_finder_budget_s=None is rejected; '
                    'omit the setting to disable the wall limit',
                ),
                diagnostics={
                    'reason': 'invalid_input',
                    'budget_reason': 'invalid_liquidus_finder_budget',
                    'liquidus_finder_budget_s': None,
                },
            )
        if raw_budget is not None and not is_declared_real_scalar(
            raw_budget, allow_numeric_str=True,
        ):
            return LiquidusSolidusResult(
                status='refused',
                warnings=('invalid liquidus_finder_budget_s: must be numeric',),
                diagnostics={'reason': 'invalid_input'},
            )
        try:
            budget_s = None if raw_budget is None else float(raw_budget)
        except (TypeError, ValueError) as exc:
            return LiquidusSolidusResult(
                status='refused',
                warnings=(f'invalid liquidus_finder_budget_s: {exc}',),
                diagnostics={'reason': 'invalid_input'},
            )
        if budget_s is not None and (not math.isfinite(budget_s) or budget_s <= 0.0):
            return LiquidusSolidusResult(
                status='refused',
                warnings=(
                    'invalid liquidus_finder_budget_s: must be finite and positive',
                ),
                diagnostics={'reason': 'invalid_input'},
            )

        # An already-projected ig bulk (the composition_projected retry) is
        # FeOt+O, not FeO/Fe2O3. Folding it again would treat buffer O as
        # ferric oxide. The outer search folds the ledger split first, so
        # the projection that builds this retry still gets the FeO_T peel.
        if not projected_retry:
            (
                composition_kg,
                composition_mol,
                composition_mol_by_account,
            ) = _liquidus_inputs_on_feo_total_iron_basis(
                composition_kg=composition_kg,
                composition_mol=composition_mol,
                composition_mol_by_account=composition_mol_by_account,
            )

        def sample_fraction(
            temperature_C: float,
        ) -> float:
            sample_fO2_log = (
                fO2_log
                if redox_state is None
                else redox_state.log_fO2_at(float(temperature_C) + CELSIUS_TO_KELVIN_OFFSET)
            )
            result = self.equilibrate(
                float(temperature_C),
                composition_kg=composition_kg,
                fO2_log=sample_fO2_log,
                pressure_bar=pressure_bar,
                composition_mol=composition_mol,
                composition_mol_by_account=composition_mol_by_account,
                species_formula_registry=species_formula_registry,
                projected_oxide_wt_pct=projected_oxide_wt_pct,
            )
            if isinstance(result.diagnostics, Mapping):
                evaluated_domain_diagnostic.update({
                    field: result.diagnostics[field]
                    for field in (
                        'authority',
                        'certified_band',
                        'projection_threshold_verdict',
                        'projection_threshold_reason',
                    )
                    if field in result.diagnostics
                })
            if result.status != 'ok':
                warning = '; '.join(result.warnings) or result.status
                # Raise the TYPED sample error so the finder preserves which
                # kind of refusal this was.  A bare RuntimeError falls through
                # to the finder's generic library-boundary guard, which mints
                # 'not_converged' -- turning 'the engine was absent'
                # (unavailable) or 'the physics is outside the model'
                # (out_of_domain) into 'the solver failed to converge', an
                # affirmative claim about a solve that never happened.
                #
                # The token fit is exact and checked, not assumed: this
                # backend's equilibrate() can only return
                # {ok, out_of_domain, not_converged, unavailable}, so the
                # non-ok branch yields exactly LIQUIDUS_REFUSAL_STATUSES
                # {not_converged, out_of_domain, unavailable} and the typed
                # error's own status validation cannot reject it.  The
                # AlphaMELTS sampler already raises this way; this site was
                # the outlier (b-299).
                raise LiquidusSampleError(
                    result.status,
                    tuple(result.warnings),
                    dict(result.diagnostics or {}),
                )
            for warning in result.warnings:
                if warning.startswith('MAGEMin: translated absolute fO2_log'):
                    continue
                if warning not in sample_warnings:
                    sample_warnings.append(warning)
            fraction = float(result.liquid_fraction)
            # The finder annotates this same dict when the sample takes
            # part in a threshold decision. One notice per mode vector.
            mode_notices = ()
            if isinstance(result.diagnostics, Mapping):
                raw_notices = result.diagnostics.get(
                    'magemin_mode_token_notices',
                )
                if isinstance(raw_notices, (list, tuple)):
                    mode_notices = raw_notices
            for notice in mode_notices:
                if (
                    isinstance(notice, dict)
                    and notice.get('kind') == 'mode_vector_renormalised'
                ):
                    renormalised_notices.append(notice)
                    return fraction, notice
            return fraction

        result = find_liquidus_solidus_by_fraction(
            sample_fraction,
            min_T_C=min_T_C,
            max_T_C=max_T_C,
            scan_step_C=scan_step_C,
            tolerance_C=tolerance_C,
            budget_s=budget_s,
        )
        warnings_out = [*result.warnings, *sample_warnings[:6]]
        diagnostics = dict(result.diagnostics or {})
        diagnostics.update(evaluated_domain_diagnostic)
        _record_mode_bracket_notices(
            diagnostics,
            warnings_out,
            renormalised_notices,
            tolerance_C,
        )
        # An ig-order drop is a refusal of the requested bulk (status stays
        # out_of_domain — not ok). The freeze gate is allowed to predict on
        # the projected bulk, so the search for that different bulk is
        # attached here, once, with the drop notice. A second drop does not
        # recurse.
        notice = (
            None
            if projected_retry
            else composition_projected_liquidus_notice(diagnostics)
        )
        if (
            notice is not None
            and result.status == 'out_of_domain'
        ):
            threshold_verdict = diagnostics.get(
                'projection_threshold_verdict'
            )
            refusal = None if threshold_verdict == 'clear' else (
                diagnostics.get('projection_threshold_reason')
                or COMPOSITION_PROJECTED
            )
            if refusal is not None:
                diagnostics['composition_projected_notice'] = {
                    **notice, 'reason': refusal,
                }
                return LiquidusSolidusResult(
                    status='out_of_domain',
                    warnings=tuple([*warnings_out, refusal]),
                    samples=result.samples,
                    iterations=result.iterations,
                    diagnostics=diagnostics,
                )
            projection_payload = (
                diagnostics.get('input_composition_projection') or {}
            )
            folded_wt = projection_payload.get(
                'magemin_projected_composition_wt_pct'
            )
            projected_bulk_wt_pct = (
                dict(folded_wt) if isinstance(folded_wt, Mapping) else None
            )
            projected = self.find_liquidus_solidus(
                fO2_log=fO2_log,
                redox_state=redox_state,
                pressure_bar=pressure_bar,
                composition_kg=composition_kg,
                composition_mol=composition_mol,
                composition_mol_by_account=composition_mol_by_account,
                species_formula_registry=species_formula_registry,
                min_T_C=min_T_C,
                max_T_C=max_T_C,
                scan_step_C=scan_step_C,
                tolerance_C=tolerance_C,
                projected_retry=True,
                projected_oxide_wt_pct=projected_bulk_wt_pct,
            )
            diagnostics['projected_liquidus_status'] = projected.status
            diagnostics['projected_liquidus_diagnostics'] = dict(
                projected.diagnostics or {}
            )
            diagnostics['composition_projected_notice'] = notice
            if (
                projected.status == 'ok'
                and projected.solidus_T_C is not None
                and projected.liquidus_T_C is not None
            ):
                return LiquidusSolidusResult(
                    liquidus_T_C=projected.liquidus_T_C,
                    liquidus_T_K=projected.liquidus_T_K,
                    solidus_T_C=projected.solidus_T_C,
                    liquid_fraction=projected.liquid_fraction,
                    status='out_of_domain',
                    warnings=tuple([
                        *warnings_out,
                        *projected.warnings,
                        (
                            'MAGEMin liquidus is the projected bulk; '
                            'dropped components stay a composition_projected '
                            'refusal, not status=ok'
                        ),
                    ]),
                    samples=projected.samples,
                    iterations=projected.iterations,
                    diagnostics=diagnostics,
                )
            warnings_out = [
                *warnings_out,
                *projected.warnings,
                (
                    'composition_projected bulk has no projected liquidus; '
                    f'status={projected.status}'
                ),
            ]
        return LiquidusSolidusResult(
            liquidus_T_C=result.liquidus_T_C,
            liquidus_T_K=result.liquidus_T_K,
            solidus_T_C=result.solidus_T_C,
            liquid_fraction=result.liquid_fraction,
            status=result.status,
            warnings=tuple(warnings_out),
            samples=result.samples,
            iterations=result.iterations,
            diagnostics=diagnostics,
        )

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------

    @staticmethod
    def _locate_binary(explicit: Optional[Any]) -> Optional[Path]:
        """
        Find the compiled MAGEMin binary.

        Order of preference:
            1. explicit path from config (``binary_path``)
            2. ``engines/magemin/{,bin/}MAGEMin`` relative to repo root
            3. ``../MAGEMin/MAGEMin`` — a sibling clone built in place
               (the documented build location, see ``pyproject.toml``
               ``[magemin]``)
            4. ``MAGEMin`` on the system PATH

        ``initialize()`` probes ``engines.local.toml`` before this helper when
        no explicit ``binary_path`` is supplied.
        """
        if explicit:
            path = Path(str(explicit)).expanduser()
            if path.exists():
                return path
            return None

        project_root = Path(__file__).resolve().parent.parent.parent
        candidates = [
            project_root / 'engines' / 'magemin' / 'MAGEMin',
            project_root / 'engines' / 'magemin' / 'bin' / 'MAGEMin',
            project_root.parent / 'MAGEMin' / 'MAGEMin',
        ]
        for candidate in candidates:
            if candidate.exists() and os.access(candidate, os.X_OK):
                return candidate

        which = shutil.which('MAGEMin')
        if which:
            return Path(which)

        return None

    def _resolve_binary_path(self) -> Optional[Path]:
        explicit_path = self._config.get('binary_path')
        if explicit_path:
            return self._locate_binary(explicit_path)

        from simulator.engine_local_config import configured_magemin_binary_path

        binary_path = configured_magemin_binary_path()
        if binary_path is None:
            binary_path = self._locate_binary(None)
        return binary_path

    @staticmethod
    def _locked_binary_version(binary: Path) -> Optional[str]:
        from simulator.engine_local_config import load_engine_lock, sha256_file

        try:
            pin = load_engine_lock().engines['magemin']
            if (
                pin.reference_version_banner is not None
                and sha256_file(binary) == f'sha256:{pin.reference_sha256}'
            ):
                return pin.reference_version_banner
        except (OSError, ValueError):
            pass
        return None

    def get_engine_version(self) -> str:
        from simulator.engine_local_config import (
            cache_version_for,
            warn_legacy_once,
        )

        config_version = cache_version_for('magemin')
        if config_version is not None:
            return config_version

        binary_path = self._binary_path or self._resolve_binary_path()
        if binary_path is None:
            return 'unavailable'
        resolved_binary_path = binary_path.resolve()
        try:
            binary_stat = resolved_binary_path.stat()
        except OSError:
            version_key = None
        else:
            version_key = (
                str(resolved_binary_path),
                binary_stat.st_ino,
                binary_stat.st_size,
                binary_stat.st_mtime_ns,
            )
        with _MAGEMIN_ENGINE_VERSION_CACHE_LOCK:
            legacy = (
                _MAGEMIN_ENGINE_VERSION_CACHE.get(version_key)
                if version_key is not None
                else None
            )
            if legacy is None:
                legacy = self._locked_binary_version(resolved_binary_path)
            if legacy is None:
                try:
                    probe_timeout_s = 5
                    with (
                        _magemin_subprocess_slot(probe_timeout_s),
                        tempfile.TemporaryDirectory() as tmpdir,
                    ):
                        result = subprocess.run(
                            [
                                str(resolved_binary_path),
                                '--version',
                                '--db',
                                self._effective_database(),
                            ],
                            cwd=tmpdir,
                            capture_output=True,
                            text=True,
                            timeout=probe_timeout_s,
                            env=_magemin_subprocess_env(),
                        )
                    lines = (result.stdout or result.stderr).strip().splitlines()
                    if result.returncode == 0 and lines:
                        legacy = lines[0].strip()
                except (
                    OSError,
                    subprocess.TimeoutExpired,
                ):
                    pass
            if legacy and version_key is not None:
                _MAGEMIN_ENGINE_VERSION_CACHE[version_key] = legacy
        warn_legacy_once(
            'magemin',
            'engines.local.toml absent; using legacy MAGEMin '
            'path-based identity for cache comparison',
        )
        return legacy or 'unavailable'

    def _import_magemin_bridge(
        self, *, requested: Optional[Any]
    ) -> Tuple[Optional[str], Optional[Any]]:
        """
        Resolve the bridge to MAGEMin.

        Returns ``(bridge_name, module)``.  ``module`` is the imported
        Python module for the ``pymagemin`` / ``ctypes`` / ``julia``
        bridges, and ``None`` for the ``subprocess`` bridge (the compiled
        binary is the bridge — there is nothing to import).  Returns
        ``('subprocess', None)`` as the final fallback whenever a binary
        was located, so a built MAGEMin is always usable even with no
        Python package installed.  Returns ``(None, None)`` only if no
        bridge at all can be resolved.  Never raises.

        MAGEMin has no PyPI package, so the published bridges are:
            - ``subprocess``: drive the compiled ``MAGEMin`` binary
              directly (the supported default).
            - ``pymagemin``: third-party ctypes wrapper (rare).
            - direct ``ctypes`` against ``libMAGEMin.so``/``.dylib``
              shipped with the binary.
            - ``julia`` bridge via ``MAGEMin_C.jl`` for PyJulia /
              juliacall users.

        Autodetect order is ``subprocess``. Optional Python/Julia
        bridges are selected only when explicitly requested. ``ctypes``
        remains explicit-only: its struct marshaling is unimplemented
        (``_call_magemin`` raises for it).
        """
        normalised = (str(requested).lower().strip()
                      if requested is not None else None)

        if normalised is None and self._binary_path is not None:
            return DEFAULT_MAGEMIN_BRIDGE, None

        if normalised == 'pymagemin':
            try:
                import pymagemin  # type: ignore[import-not-found]
                return 'pymagemin', pymagemin
            except ImportError as exc:
                self._last_error = f'pymagemin import failed: {exc}'

        # ctypes only when explicitly requested — see docstring.
        if normalised == 'ctypes':
            ctypes_module = self._try_ctypes_bridge()
            if ctypes_module is not None:
                return 'ctypes', ctypes_module
            self._last_error = (
                'MAGEMin ctypes bridge unavailable '
                '(libMAGEMin shared library not found)'
            )

        if normalised == 'julia':
            try:
                import julia  # type: ignore[import-not-found]
            except ImportError as exc:
                self._last_error = (
                    'julia bridge import failed: '
                    f'{type(exc).__name__}: {exc}'
                )
            else:
                try:
                    from julia.core import (
                        JuliaError,
                        JuliaNotFound,
                        UnsupportedPythonError,
                    )
                except ImportError as exc:
                    self._last_error = (
                        'julia bridge import failed: '
                        f'{type(exc).__name__}: {exc}'
                    )
                else:
                    try:
                        # PyJulia's Main loader constructs Julia here, and its
                        # runtime discovery can fail before Main is returned.
                        # https://github.com/JuliaPy/pyjulia/blob/master/src/julia/core.py#L420
                        # PyJulia raises JuliaNotFound for missing runtimes and
                        # a plain RuntimeError for Julia < 0.7 at core.py#L438.
                        # https://github.com/JuliaPy/pyjulia/blob/v0.6.2/src/julia/juliainfo.py#L55
                        from julia import Main as JuliaMain  # noqa: F401
                    except ImportError as exc:
                        self._last_error = (
                            'julia bridge import failed: '
                            f'{type(exc).__name__}: {exc}'
                        )
                    except (
                        JuliaError,
                        JuliaNotFound,
                        UnsupportedPythonError,
                        OSError,
                        subprocess.SubprocessError,
                    ) as exc:
                        self._last_error = (
                            'julia bridge import failed: '
                            f'{type(exc).__name__}: {exc}'
                        )
                    except RuntimeError as exc:
                        if str(exc) != 'PyJulia does not support Julia < 0.7 anymore':
                            raise
                        self._last_error = (
                            'julia bridge import failed: '
                            f'{type(exc).__name__}: {exc}'
                        )
                    else:
                        try:
                            JuliaMain.eval('import MAGEMin_C')
                            return 'julia', julia
                        except JuliaError as exc:
                            self._last_error = (
                                'julia bridge import failed: '
                                f'{type(exc).__name__}: {exc}'
                            )

        # Subprocess fallback: the binary located in initialize() is
        # itself the bridge.  This is the supported default — MAGEMin
        # ships no PyPI package, so a built binary must always be usable.
        if normalised == 'subprocess' and self._binary_path is not None:
            return DEFAULT_MAGEMIN_BRIDGE, None

        warnings.warn(
            'MAGEMin not available; silicate-melt shadow backend disabled',
            stacklevel=2,
        )
        return None, None

    def _try_ctypes_bridge(self) -> Optional[Any]:
        """
        Look for ``libMAGEMin`` next to the binary and wrap it in
        ctypes.  Returns the loaded ``ctypes.CDLL`` or None.
        """
        if self._binary_path is None:
            return None

        binary_dir = self._binary_path.parent
        library_candidates = [
            binary_dir / 'libMAGEMin.so',
            binary_dir / 'libMAGEMin.dylib',
            binary_dir / 'MAGEMin.dll',
            binary_dir / 'lib' / 'libMAGEMin.so',
            binary_dir / 'lib' / 'libMAGEMin.dylib',
        ]
        for candidate in library_candidates:
            if candidate.exists():
                try:
                    import ctypes
                    return ctypes.CDLL(str(candidate))
                except OSError as exc:
                    self._last_error = (
                        f'libMAGEMin load failed at {candidate}: {exc}'
                    )
                    continue
        return None

    # ------------------------------------------------------------------
    # Library call
    # ------------------------------------------------------------------

    # Local MAGEMin 1.9.6 ``--help`` declares a DB-specific ``--Bulk`` order.
    # Keep this table exact: the CLI is positional and silently accepts
    # wrongly shaped vectors.
    _DB_BULK_ORDERS: Dict[str, Tuple[str, ...]] = {
        'ig': (
            'SiO2', 'Al2O3', 'CaO', 'MgO', 'FeOt', 'K2O', 'Na2O',
            'TiO2', 'O', 'Cr2O3', 'H2O',
        ),
        'igad': (
            'SiO2', 'Al2O3', 'CaO', 'MgO', 'FeOt', 'K2O', 'Na2O',
            'TiO2', 'O', 'Cr2O3',
        ),
        'mp': (
            'SiO2', 'Al2O3', 'CaO', 'MgO', 'FeOt', 'K2O', 'Na2O',
            'TiO2', 'O', 'MnO', 'H2O',
        ),
        'mb': (
            'SiO2', 'Al2O3', 'CaO', 'MgO', 'FeOt', 'K2O', 'Na2O',
            'TiO2', 'O', 'H2O',
        ),
        'um': ('SiO2', 'Al2O3', 'MgO', 'FeOt', 'O', 'H2O', 'S'),
        'ume': (
            'SiO2', 'Al2O3', 'MgO', 'FeOt', 'O', 'H2O', 'S', 'CaO',
            'Na2O',
        ),
        'mtl': ('SiO2', 'Al2O3', 'CaO', 'MgO', 'FeOt', 'Na2O'),
    }
    # Only the ig database's fO2 carriers have been established here. Other
    # databases retain conservative native-control validation until their
    # redox carriers are known.
    _DB_FO2_REDOX_CARRIERS: Dict[str, Tuple[str, ...]] = {
        'ig': ('FeOt', 'O'),
    }
    _IG_BULK_ORDER: Tuple[str, ...] = _DB_BULK_ORDERS['ig']
    _MAGEMIN_INPUT_BASIS: Tuple[str, ...] = _MAGEMIN_ENGINE_INPUT_BASIS
    # Current standard atomic weights used for FeOt total-iron conversion.
    # The shared accounting table is rounded for legacy kg<->mol tests.
    _FE_MOLAR_MASS_G_PER_MOL = 55.845
    _O_MOLAR_MASS_G_PER_MOL = 15.999
    _FEO_MOLAR_MASS_G_PER_MOL = (
        _FE_MOLAR_MASS_G_PER_MOL + _O_MOLAR_MASS_G_PER_MOL
    )
    _FE2O3_MOLAR_MASS_G_PER_MOL = (
        2 * _FE_MOLAR_MASS_G_PER_MOL + 3 * _O_MOLAR_MASS_G_PER_MOL
    )
    _EXCESS_O_FROM_FE2O3_FACTOR = (
        _O_MOLAR_MASS_G_PER_MOL / _FE2O3_MOLAR_MASS_G_PER_MOL
    )
    # Lunar/Apollo bulk chemistry reports total iron as ``FeO`` / ``FeO_T`` —
    # a spectroscopy bookkeeping convention, not literal stoichiometric FeO.
    # MAGEMin still needs a nonzero ``O`` bulk component for the qfm buffer.
    # When no explicit ``Fe2O3`` is present, provision redox O from the total
    # iron inventory using the same half-O-per-Fe stoichiometry as explicit
    # Fe2O3 excess oxygen (mass-conserving with the Fe2O3 path above).
    _EXCESS_O_FROM_FEO_TOTAL_IRON_FACTOR = (
        _O_MOLAR_MASS_G_PER_MOL / (2.0 * _FEO_MOLAR_MASS_G_PER_MOL)
    )

    # fO2 buffers MAGEMin's CLI accepts (``--buffer=``).  The simulator
    # works in absolute log10(fO2); MAGEMin's single-point CLI takes a
    # named buffer, so absent an explicit buffer config the adapter uses
    # ``qfm`` (the closest analog for the simulator's reducing regimes)
    # and records that substitution as a warning upstream.
    _BUFFER_CHOICES: frozenset = frozenset({
        'qfm', 'mw', 'qif', 'nno', 'hm', 'cco',
    })

    @staticmethod
    def _pressure_bar_to_GPa(pressure_bar: float) -> float:
        """Convert pressure from bar to GPa.  1 GPa = 10000 bar."""
        return float(pressure_bar) / 1.0e4

    @staticmethod
    def _GPa_to_kbar(pressure_GPa: float) -> float:
        """Convert pressure from GPa to kilobar.  1 GPa = 10 kbar."""
        return float(pressure_GPa) * 10.0

    def _magemin_timeout_diagnostic_detail(
        self,
        *,
        bulk_projection: _MAGEMinBulkProjection,
        composition_mol: Optional[Mapping[str, float]],
        temperature_C: float,
        pressure_bar: float,
        pressure_kbar: float,
        fO2_log: float,
    ) -> str:
        """Return a bounded record of the exact timed-out MAGEMin request."""
        args, buffer_name, buffer_n, _buffer_warnings = (
            self._build_magemin_subprocess_args(
                bulk_projection=bulk_projection,
                temperature_C=temperature_C,
                pressure_kbar=pressure_kbar,
                fO2_log=fO2_log,
            )
        )
        payload = {
            'composition_mol': composition_mol or {},
            'composition_wt_pct': bulk_projection.composition_wt_pct,
            'projected_bulk_vector_wt_pct': bulk_projection.vector,
            'oxide_names': bulk_projection.order,
            'temperature_C': temperature_C,
            'pressure_bar': pressure_bar,
            'pressure_kbar': pressure_kbar,
            'fO2_log': fO2_log,
            'buffer': buffer_name,
            'buffer_n': buffer_n,
            'database': self._effective_database(),
            'argv': args,
        }
        return self._encode_magemin_timeout_diagnostic(payload)

    def _magemin_timeout_diagnostic_detail_safely(
        self,
        *,
        bulk_projection: _MAGEMinBulkProjection,
        composition_mol: Optional[Mapping[str, float]],
        temperature_C: float,
        pressure_bar: float,
        pressure_kbar: float,
        fO2_log: float,
    ) -> str:
        try:
            return self._magemin_timeout_diagnostic_detail(
                bulk_projection=bulk_projection,
                composition_mol=composition_mol,
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                pressure_kbar=pressure_kbar,
                fO2_log=fO2_log,
            )
        except Exception as exc:
            try:
                return self._encode_magemin_timeout_diagnostic({
                    'diagnostic_capture_error': type(exc).__name__,
                    'composition_mol': composition_mol or {},
                    'composition_wt_pct': bulk_projection.composition_wt_pct,
                    'projected_bulk_vector_wt_pct': bulk_projection.vector,
                    'oxide_names': bulk_projection.order,
                    'temperature_C': temperature_C,
                    'pressure_bar': pressure_bar,
                    'pressure_kbar': pressure_kbar,
                    'fO2_log': fO2_log,
                    'buffer': None,
                    'buffer_n': None,
                    'database': self._effective_database(),
                    'argv': [],
                    'argv_truncated': True,
                })
            except Exception:
                return '{"diagnostic_capture_error":"capture_failed"}'

    @staticmethod
    def _encode_magemin_timeout_diagnostic(
        payload: Dict[str, Any],
    ) -> str:
        """Encode one fixed-shape request record under the log-line cap."""

        def text(value: Any, limit: int) -> tuple[str, bool]:
            rendered = str(value)
            if len(rendered) <= limit:
                return rendered, False
            return rendered[:limit - 14] + '...[truncated]', True

        def value(raw: Any) -> tuple[Any, bool]:
            if raw is None:
                return None, False
            try:
                number = float(raw)
            except (TypeError, ValueError):
                return text(raw, _MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_VALUE_CHARS)
            return (number, False) if math.isfinite(number) else (str(number), False)

        def entries(raw: Any) -> tuple[list[list[Any]], bool]:
            if not isinstance(raw, Mapping):
                return [], bool(raw)
            ordered = sorted(raw.items(), key=lambda pair: str(pair[0]))
            truncated = len(ordered) > _MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_ENTRIES
            bounded = []
            for name, raw_value in ordered[
                :_MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_ENTRIES
            ]:
                safe_name, name_cut = text(
                    name,
                    _MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_NAME_CHARS,
                )
                safe_value, value_cut = value(raw_value)
                bounded.append([safe_name, safe_value])
                truncated = truncated or name_cut or value_cut
            return bounded, truncated

        mol, mol_truncated = entries(payload.get('composition_mol') or {})
        wt_pct, wt_pct_truncated = entries(
            payload.get('composition_wt_pct') or {}
        )
        vectors = payload.get('projected_bulk_vector_wt_pct', ())
        vectors = vectors if isinstance(vectors, (list, tuple)) else ()
        vector_truncated = len(vectors) > _MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_ENTRIES
        vector = [
            value(item)[0]
            for item in vectors[:_MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_ENTRIES]
        ]
        names = payload.get('oxide_names', ())
        names = names if isinstance(names, (list, tuple)) else ()
        argv = payload.get('argv', ())
        argv = argv if isinstance(argv, (list, tuple)) else ()
        oxide_names = [
            text(item, _MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_NAME_CHARS)[0]
            for item in names[:_MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_ENTRIES]
        ]
        argv_out = [
            text(item, _MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_ARG_CHARS)[0]
            for item in argv[:_MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_ENTRIES]
        ]
        database, database_cut = text(
            payload.get('database', ''),
            _MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_ARG_CHARS,
        )
        buffer = payload.get('buffer')
        if buffer is not None:
            buffer = text(buffer, 48)[0]

        # The fixed entry and string caps keep this record below 8 KiB even
        # when a configured path, database name, or input mapping is huge.
        record = {
            'composition_mol': mol,
            'composition_mol_truncated': mol_truncated,
            'composition_wt_pct': dict(wt_pct),
            'composition_wt_pct_truncated': wt_pct_truncated,
            'projected_bulk_vector_wt_pct': vector,
            'projected_bulk_vector_truncated': vector_truncated,
            'oxide_names': oxide_names,
            'temperature_C': value(payload.get('temperature_C'))[0],
            'pressure_bar': value(payload.get('pressure_bar'))[0],
            'pressure_kbar': value(payload.get('pressure_kbar'))[0],
            'fO2_log': value(payload.get('fO2_log'))[0],
            'buffer': buffer,
            'buffer_n': value(payload.get('buffer_n'))[0],
            'database': database,
            'database_truncated': database_cut,
            'argv': argv_out,
            'argv_truncated': (
                len(argv) > _MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_ENTRIES
                or bool(payload.get('argv_truncated'))
                or database_cut
                or any(
                    len(str(item)) > _MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_ARG_CHARS
                    for item in argv
                )
            ),
        }
        if payload.get('diagnostic_capture_error'):
            record['diagnostic_capture_error'] = str(
                payload['diagnostic_capture_error']
            )[:64]
        detail = json.dumps(
            record,
            ensure_ascii=True,
            allow_nan=False,
            separators=(',', ':'),
            sort_keys=True,
        )
        if len(detail) > _MAGEMIN_TIMEOUT_DIAGNOSTIC_MAX_CHARS:
            raise ValueError('bounded MAGEMin timeout record exceeded its cap')
        return detail

    @staticmethod
    def _attach_magemin_timeout_diagnostic(
        timeout: EngineWorkerTimeout,
        detail: str,
    ) -> EngineWorkerTimeout:
        timeout.diagnostic_detail = detail
        timeout.args = (f'{timeout}; MAGEMin request: {detail}',)
        return timeout

    def _call_magemin(
        self,
        bulk_projection: _MAGEMinBulkProjection,
        temperature_C: float,
        pressure_bar: float,
        fO2_log: float,
        call_timeout_s: Optional[float] = None,
        capture_native_activities: bool = False,
        composition_mol: Optional[Mapping[str, float]] = None,
    ) -> Any:
        """
        Invoke MAGEMin via whichever bridge ``initialize`` selected.

        The supported default is the ``subprocess`` bridge, which drives
        the compiled ``MAGEMin`` binary directly.  The optional
        ``pymagemin`` / ``julia`` bridges assume a high-level
        ``minimize`` / ``single_point_minimization`` entry point.

        Pressure unit handling: the binding-spec contract (§4) is in GPa,
        whereas the MAGEMin binary's CLI takes kilobar.  ``pressure_bar``
        is converted ``bar -> GPa`` (1 GPa = 10000 bar) and then
        ``GPa -> kbar`` (1 GPa = 10 kbar) at the binary boundary, with
        both steps named so the conversion is auditable.
        """
        module = self._magemin_module
        call_started = time.monotonic()
        temperature_C, pressure_bar, fO2_log, call_timeout_s = (
            _admit_magemin_call_scalars(
                temperature_C,
                pressure_bar,
                fO2_log,
                call_timeout_s,
            )
        )
        temperature_K = temperature_C + CELSIUS_TO_KELVIN_OFFSET
        pressure_GPa = self._pressure_bar_to_GPa(pressure_bar)
        pressure_kbar = self._GPa_to_kbar(pressure_GPa)

        # Even in-process bridges cannot be cancelled mid-call, but refuse to
        # start a new evaluation once the residual aggregate budget is gone.
        if call_timeout_s is not None:
            remaining = call_timeout_s
            if not math.isfinite(remaining) or remaining <= 0.0:
                raise _MAGEMinEngineLifecycleError(
                    'MAGEMinAggregateBudgetExceeded',
                    'MAGEMin call cancelled: aggregate liquidus budget exhausted',
                )

        if self._bridge == 'pymagemin':
            for name in ('minimize', 'run', 'equilibrium'):
                fn = getattr(module, name, None)
                if not callable(fn):
                    continue
                call_kwargs = {
                    'composition': bulk_projection.composition_wt_pct,
                    'T_C': temperature_C,
                    'T_K': temperature_K,
                    'P_GPa': pressure_GPa,
                    'P_kbar': pressure_kbar,
                    'log_fO2': fO2_log,
                    'database': self._effective_database(),
                }
                try:
                    return fn(**call_kwargs)
                except Exception as exc:  # noqa: BLE001 - third-party call
                    if self._binary_path is not None:
                        return self._call_magemin_subprocess_after_bridge_failure(
                            bulk_projection=bulk_projection,
                            temperature_C=temperature_C,
                            pressure_kbar=pressure_kbar,
                            fO2_log=fO2_log,
                            bridge='pymagemin',
                            exc=exc,
                            call_timeout_s=self._residual_call_timeout_s(
                                call_timeout_s,
                                call_started,
                            ),
                        )
                    raise _magemin_bridge_failure_error(exc) from exc
            if self._binary_path is not None:
                return self._call_magemin_subprocess_after_bridge_failure(
                    bulk_projection=bulk_projection,
                    temperature_C=temperature_C,
                    pressure_kbar=pressure_kbar,
                    fO2_log=fO2_log,
                    bridge='pymagemin',
                    exc=RuntimeError('pymagemin exposes no minimize/run/equilibrium entry point'),
                    call_timeout_s=self._residual_call_timeout_s(
                        call_timeout_s,
                        call_started,
                    ),
                )

        if self._bridge == 'julia':
            JuliaMain = module.Main  # type: ignore[attr-defined]
            # The Julia bridge expects a dict of oxide wt% and returns
            # a struct.  This is a thin wrapper — full marshaling is
            # the responsibility of MAGEMin_C.jl.
            single_point_minimization = (
                JuliaMain.MAGEMin.single_point_minimization
            )
            call_args = (
                bulk_projection.composition_wt_pct,
                temperature_K,
                pressure_kbar,
                self._effective_database(),
                fO2_log,
            )
            try:
                return single_point_minimization(*call_args)
            except Exception as exc:  # noqa: BLE001 - third-party call
                if self._binary_path is not None:
                    return self._call_magemin_subprocess_after_bridge_failure(
                        bulk_projection=bulk_projection,
                        temperature_C=temperature_C,
                        pressure_kbar=pressure_kbar,
                        fO2_log=fO2_log,
                        bridge='julia',
                        exc=exc,
                        call_timeout_s=self._residual_call_timeout_s(
                            call_timeout_s,
                            call_started,
                        ),
                    )
                raise _magemin_bridge_failure_error(exc) from exc

        if self._bridge == 'ctypes':
            # ctypes path is intentionally NOT auto-marshaled here —
            # the C API needs careful struct setup that depends on
            # the exact MAGEMin build. This is an environment/configuration
            # failure, not a chemistry result, so callers must not cache it.
            raise _MAGEMinEngineCallError(
                'MAGEMinBridgeUnavailable',
                'MAGEMin ctypes bridge marshaling is not implemented; '
                'use the default subprocess bridge or configure '
                'python_bridge="julia"',
                failure_disposition='environment',
            )

        if self._bridge == 'subprocess' or capture_native_activities:
            if self._subprocess_pool is not None:
                warm_timeout_s = float(self._config.get(
                    'warm_call_timeout_s',
                    MAGEMIN_WARM_CALL_TIMEOUT_S,
                ))
                startup_timeout_s = float(self._config.get(
                    'worker_startup_timeout_s', 30.0
                ))
                # Bootstrap returns before the binary is executed, so the
                # first job pays the page-in. Billing that job to the warm
                # wall makes a cold launch look like an equilibrium timeout:
                # the freeze gate records environment_retries and the killed
                # slot is launched again on the retry. Later jobs keep the
                # warm wall. An explicit call budget is not widened.
                # First job: max(15, 30) = 30. Parent envelope is
                # 30 + 30 + 1 + 0.25 + 1.1 + 0.05 = 62.4 s.
                # Later jobs stay 15 + 30 + 1 + 0.25 + 1.1 + 0.05 = 47.4 s.
                first_binary_launch = (
                    call_timeout_s is None
                    and not self._magemin_pool_job_admitted
                )
                if first_binary_launch:
                    timeout_s = max(warm_timeout_s, startup_timeout_s)
                elif call_timeout_s is None:
                    timeout_s = warm_timeout_s
                else:
                    timeout_s = min(warm_timeout_s, float(call_timeout_s))
                future_timeout_s = WarmEngineWorker._caller_future_timeout_s(
                    timeout_s,
                    startup_timeout_s,
                )
                if call_timeout_s is not None:
                    future_timeout_s = min(
                        future_timeout_s,
                        float(call_timeout_s),
                    )
                try:
                    # The parent owns the slot across submission and abort.
                    # Neither the job nor Future watchdog runs in the queue.
                    with _magemin_subprocess_slot(future_timeout_s):
                        self._magemin_pool_job_admitted = True
                        future = self._subprocess_pool.submit({
                            'bulk_projection': bulk_projection,
                            'temperature_C': temperature_C,
                            'pressure_kbar': pressure_kbar,
                            'fO2_log': fO2_log,
                            # The pool's job wall starts after worker startup;
                            # Future.result below also bounds queue/startup waits.
                            # This subprocess wall is secondary containment for
                            # platforms without process-group cleanup.
                            'call_timeout_s': timeout_s + 0.5,
                            'capture_native_activities': capture_native_activities,
                        }, timeout_s=timeout_s)
                        try:
                            return future.result(timeout=future_timeout_s)
                        except FutureTimeoutError as exc:
                            worker_timeout = isinstance(exc, EngineWorkerTimeout)
                            if not worker_timeout:
                                future.cancel()
                            detail = self._magemin_timeout_diagnostic_detail_safely(
                                bulk_projection=bulk_projection,
                                composition_mol=composition_mol,
                                temperature_C=temperature_C,
                                pressure_bar=pressure_bar,
                                pressure_kbar=pressure_kbar,
                                fO2_log=fO2_log,
                            )
                            self._subprocess_pool._abort_request(
                                future, diagnostic_detail=detail,
                            )
                            if worker_timeout:
                                self._attach_magemin_timeout_diagnostic(exc, detail)
                                raise
                            timeout = EngineWorkerTimeout(
                                'MAGEMin subprocess pool', future_timeout_s, phase='job',
                            )
                            self._attach_magemin_timeout_diagnostic(timeout, detail)
                            raise timeout from exc
                        except (OSError, subprocess.SubprocessError, MemoryError) as exc:
                            raise _MAGEMinEngineCallError(
                                type(exc).__name__,
                                f'MAGEMin warm worker could not be started: {exc}',
                                failure_disposition='environment',
                            ) from exc
                except (_EngineSlotUnavailable, EngineWorkerTimeout):
                    raise
                except (
                    EngineWorkerDied,
                    EngineWorkerPoolLifecycleError,
                    EngineWorkerUnavailable,
                ) as exc:
                    try:
                        self.close()
                    except Exception as cleanup_error:  # noqa: BLE001 - preserve worker death
                        add_note = getattr(exc, 'add_note', None)
                        if callable(add_note):
                            add_note(
                                f'MAGEMin worker cleanup also failed: {cleanup_error}'
                            )
                    raise _MAGEMinEngineLifecycleError(
                        type(exc).__name__, str(exc)
                    ) from exc
                except EngineWorkerRemoteError as exc:
                    if exc.exc_name in (
                        _MAGEMinEngineCallError.__name__,
                        _MAGEMinEngineLifecycleError.__name__,
                    ):
                        exception_type, separator, engine_message = (
                            exc.detail.partition(': ')
                        )
                        if not separator:
                            exception_type = exc.exc_name
                            engine_message = exc.detail
                        error_type = (
                            _MAGEMinEngineLifecycleError
                            if exc.exc_name
                            == _MAGEMinEngineLifecycleError.__name__
                            else _MAGEMinEngineCallError
                        )
                        raise error_type(
                            exception_type,
                            engine_message,
                            failure_disposition=exc.failure_disposition,
                        ) from exc

                    remote_exception = getattr(builtins, exc.exc_name, None)
                    remote_message = (
                        f'{exc.detail}\nRemote worker traceback:\n'
                        f'{exc.remote_traceback}'
                    )
                    if (
                        isinstance(remote_exception, type)
                        and issubclass(remote_exception, Exception)
                    ):
                        try:
                            reconstructed = remote_exception(remote_message)
                        except Exception:
                            raise EngineWorkerRemoteError(
                                exc.exc_name,
                                remote_message,
                                exc.remote_traceback,
                            ) from exc
                        raise reconstructed from exc
                    raise EngineWorkerRemoteError(
                        exc.exc_name,
                        remote_message,
                        exc.remote_traceback,
                    ) from exc
            return self._call_magemin_subprocess(
                bulk_projection=bulk_projection,
                temperature_C=temperature_C,
                pressure_kbar=pressure_kbar,
                fO2_log=fO2_log,
                call_timeout_s=call_timeout_s,
                capture_native_activities=capture_native_activities,
            )

        raise RuntimeError(
            f'MAGEMin bridge {self._bridge!r} has no recognised entry point')

    @staticmethod
    def _residual_call_timeout_s(
        call_timeout_s: Optional[float],
        started_at: float,
    ) -> Optional[float]:
        if call_timeout_s is None:
            return None
        residual = float(call_timeout_s) - max(
            0.0,
            time.monotonic() - float(started_at),
        )
        if not math.isfinite(residual) or residual <= 0.0:
            raise _MAGEMinEngineLifecycleError(
                'MAGEMinAggregateBudgetExceeded',
                'MAGEMin bridge consumed aggregate liquidus budget; '
                'subprocess retry cancelled',
            )
        return residual

    def _call_magemin_subprocess_after_bridge_failure(
        self,
        *,
        bulk_projection: _MAGEMinBulkProjection,
        temperature_C: float,
        pressure_kbar: float,
        fO2_log: float,
        bridge: str,
        exc: Exception,
        call_timeout_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        message = f'MAGEMin {bridge} bridge failed; retried subprocess: {exc}'
        self._last_error = message
        try:
            raw = self._call_magemin_subprocess(
                bulk_projection=bulk_projection,
                temperature_C=temperature_C,
                pressure_kbar=pressure_kbar,
                fO2_log=fO2_log,
                call_timeout_s=call_timeout_s,
            )
        except _MAGEMinEngineCallError as subprocess_exc:
            if isinstance(subprocess_exc, _MAGEMinEngineLifecycleError):
                raise
            raise _MAGEMinEngineCallError(
                subprocess_exc.exception_type,
                f'{message}; subprocess retry failed: '
                f'{subprocess_exc.engine_message}',
                failure_disposition=subprocess_exc.failure_disposition,
            ) from subprocess_exc
        warnings_out = tuple(raw.get('buffer_warnings') or ())
        return {**raw, 'buffer_warnings': (message, *warnings_out)}

    def _build_magemin_subprocess_args(
        self,
        *,
        bulk_projection: _MAGEMinBulkProjection,
        temperature_C: float,
        pressure_kbar: float,
        fO2_log: float,
        capture_native_activities: bool = False,
    ) -> Tuple[List[str], str, float, Tuple[str, ...]]:
        """Build MAGEMin argv, optionally requesting native activities."""
        if self._binary_path is None:
            raise RuntimeError('MAGEMin subprocess bridge has no binary path')
        binary_path = self._binary_path.resolve()
        buffer_name, buffer_n, buffer_warnings = self._resolve_buffer(
            temperature_C=temperature_C,
            fO2_log=fO2_log,
        )
        args = [
            str(binary_path),
            '--Verb=0',
            f'--db={self._effective_database()}',
            f'--Temp={temperature_C:.6f}',
            f'--Pres={pressure_kbar:.6f}',
            '--sys_in=wt',
            '--Bulk=' + ','.join(f'{value:.6f}' for value in bulk_projection.vector),
            f'--buffer={buffer_name}',
            f'--buffer_n={buffer_n:.6f}',
        ]
        if capture_native_activities:
            args = [
                '--Verb=1' if item == '--Verb=0' else item
                for item in args
            ]
        # Native oxygen potential must be read back for every solve.
        args.append('--out_matlab=1')
        return args, buffer_name, buffer_n, tuple(buffer_warnings)

    def _call_magemin_subprocess(
        self,
        *,
        bulk_projection: _MAGEMinBulkProjection,
        temperature_C: float,
        pressure_kbar: float,
        fO2_log: float,
        call_timeout_s: Optional[float] = None,
        capture_native_activities: bool = False,
        slot_held: bool = False,
    ) -> Dict[str, Any]:
        """
        Drive the compiled MAGEMin binary for one single-point call.

        Builds the ``--Verb=0`` argument vector, runs the binary, and
        parses the compact ``Phase :`` / ``Mode :`` stdout block into the
        ``{'phases': {name: {'mass_kg': ...}}}`` shape ``_populate_result``
        already understands.  The buffer pseudo-phase (``qfm`` etc.) the
        binary echoes back is dropped — it is a control row, not a
        material phase.

        ``_resolve_buffer`` supplies an initial QFM offset. Native solved
        oxygen potential determines the honour verdict; one correction of
        an active QFM buffer removes the external-reference zero-point gap.

        Returns a typed mode-deficit marker when a finite mode row omits mass.
        Raises ``RuntimeError`` on a non-zero exit, a timeout, or other
        unparseable stdout — the explicit fail signal ``equilibrate()``
        converts into an empty result + warning.
        """
        args, buffer_name, buffer_n, buffer_warnings = (
            self._build_magemin_subprocess_args(
                bulk_projection=bulk_projection,
                temperature_C=temperature_C,
                pressure_kbar=pressure_kbar,
                fO2_log=fO2_log,
                capture_native_activities=capture_native_activities,
            )
        )
        configured_timeout_s = float(self._config.get('timeout_s', 60.0))
        if call_timeout_s is None:
            timeout_s = configured_timeout_s
        else:
            # Clamp per-call wall to residual aggregate budget so a call
            # started near the deadline cannot overrun by a full timeout_s.
            remaining = float(call_timeout_s)
            if not math.isfinite(remaining) or remaining <= 0.0:
                raise _MAGEMinEngineLifecycleError(
                    'MAGEMinAggregateBudgetExceeded',
                    'MAGEMin call cancelled: aggregate liquidus budget exhausted',
                )
            timeout_s = min(configured_timeout_s, remaining)
        matlab_text = ''
        with nullcontext() if slot_held else _magemin_subprocess_slot(timeout_s):
            call_started = time.monotonic()
            with tempfile.TemporaryDirectory() as tmpdir:
                for attempt in range(2):
                    remaining_timeout_s = self._residual_call_timeout_s(
                        timeout_s, call_started,
                    )
                    try:
                        completed = subprocess.run(  # noqa: S603 - adapter-built
                            args,
                            cwd=tmpdir,
                            capture_output=True,
                            text=True,
                            timeout=remaining_timeout_s,
                            check=False,
                            env=_magemin_subprocess_env(),
                        )
                    except subprocess.TimeoutExpired as exc:
                        raise _MAGEMinEngineCallError(
                            type(exc).__name__, f'MAGEMin binary timed out after '
                            f'{timeout_s:g}s',
                            failure_disposition='environment',
                        ) from exc
                    except (subprocess.SubprocessError, MemoryError) as exc:
                        raise _MAGEMinEngineCallError(
                            type(exc).__name__,
                            f'MAGEMin binary launch failed: {exc}',
                            failure_disposition='environment',
                        ) from exc
                    except OSError as exc:
                        raise _MAGEMinEngineCallError(
                            type(exc).__name__,
                            f'MAGEMin binary could not be executed: {exc}',
                            failure_disposition='environment',
                        ) from exc
                    matlab_path = Path(tmpdir) / 'output' / '_matlab_output.txt'
                    matlab_text = matlab_path.read_text() if matlab_path.exists() else ''
                    native_log, buffer_present = self._read_subprocess_fo2(
                        completed.stdout or '', matlab_text, buffer_name,
                    )
                    if (completed.returncode != 0 or attempt == 1
                            or buffer_name != 'qfm' or not buffer_present
                            or native_log is None
                            or abs(native_log - fO2_log) <= _MAGEMIN_FO2_TOL_DEX):
                        break
                    buffer_n = _magemin_corrected_buffer_offset(
                        float(f'{buffer_n:.6f}'), fO2_log, native_log,
                    )
                    buffer_warnings = (*buffer_warnings, (
                        f'MAGEMin: native fO2_log={native_log:.7g} differs from '
                        f'requested {fO2_log:.7g}; one QFM correction to '
                        f'--buffer_n={buffer_n:.6f}'
                    ))
                    args = [
                        f'--buffer_n={buffer_n:.6f}'
                        if item.startswith('--buffer_n=') else item for item in args
                    ]
                    # Never accept a stale first-attempt dump as a readback.
                    if matlab_path.exists():
                        matlab_path.unlink()

        operating_point_diagnostics = self._fo2_operating_point(
            fO2_log, native_log, buffer_present,
            database=bulk_projection.database,
            bulk_components=bulk_projection.composition_wt_pct,
        )
        operating_point_diagnostics.update({
            'applied_fO2_buffer': buffer_name,
            'applied_fO2_buffer_n': float(f'{buffer_n:.6f}'),
        })
        if buffer_name == 'qfm' and _oneill_qfm_outside_reference_band(temperature_C + CELSIUS_TO_KELVIN_OFFSET):
            operating_point_diagnostics['qfm_reference_notice'] = {
                'kind': 'out_of_certified_band', 'authority': 'extrapolated',
                'reference': 'PySulfSat Oneill linearisation; initial offset only',
                'temperature_K': temperature_C + CELSIUS_TO_KELVIN_OFFSET,
                'certified_temperature_K': list(ONEILL_QFM_TEMPERATURE_RANGE_K),
            }
            buffer_warnings = (*buffer_warnings, (
                'MAGEMin QFM initial-offset reference: out_of_certified_band '
                f'at {temperature_C + CELSIUS_TO_KELVIN_OFFSET:g} K (extrapolated)'
            ))

        if completed.returncode != 0:
            stderr = (completed.stderr or '').strip()
            raise _MAGEMinEngineCallError(
                'MAGEMinProcessExit',
                f'MAGEMin binary exited {completed.returncode}: '
                f'{stderr or "no stderr"}',
            )

        stdout_metadata: Dict[str, Any] = {}
        try:
            phases = self._parse_subprocess_stdout(
                completed.stdout or '', metadata=stdout_metadata
            )
        except _MAGEMinModeVectorMassDeficit as exc:
            return {
                'mode_vector_mass_deficit': {
                    'mode_sum': exc.mode_sum,
                    'deficit': exc.deficit,
                    'reported_mode_vector': [
                        {
                            'phase': name,
                            'mass_fraction': fraction,
                        }
                        for name, fraction in exc.parsed_modes
                    ],
                },
                'mode_token_notices': tuple(
                    stdout_metadata.get('mode_token_notices', ())
                ),
                'buffer_warnings': (
                    *buffer_warnings,
                    *stdout_metadata.get('mode_token_diagnostics', ()),
                ),
                'operating_point_diagnostics': operating_point_diagnostics,
            }
        if not phases:
            _raise_magemin_output_invalid(
                'MAGEMin binary produced no parseable Phase/Mode block'
            )
        result = {
            'phases': phases,
            'mode_token_notices': tuple(
                stdout_metadata.get('mode_token_notices', ())
            ),
            'buffer_warnings': (
                *buffer_warnings,
                *stdout_metadata.get('mode_token_diagnostics', ()),
            ),
            'operating_point_diagnostics': operating_point_diagnostics,
        }
        if capture_native_activities:
            from engines.magemin.domain import MAGEMIN_NATIVE_MELT_ACTIVITIES

            native_fields = self._parse_subprocess_native_activities(matlab_text)
            result.update({
                'native_activities': {
                    formula: native_fields[field]
                    for formula, (field, _polymorph)
                    in MAGEMIN_NATIVE_MELT_ACTIVITIES.items()
                    if field in native_fields
                },
                'solver_status': stdout_metadata.get('solver_status'),
                'native_phase': stdout_metadata.get('phase_names'),
                'native_mode': stdout_metadata.get('mode_fractions'),
                'iterations': self._parse_subprocess_iterations(
                    completed.stdout or ''
                ),
            })
        return result

    def _build_ig_bulk_vector(
        self, composition_wt_pct: Mapping[str, float]
    ) -> List[float]:
        return list(
            self._build_db_bulk_projection(
                composition_wt_pct, database='ig',
            ).vector
        )

    def _build_db_bulk_projection(
        self,
        composition_wt_pct: Mapping[str, float],
        *,
        database: Optional[str] = None,
    ) -> _MAGEMinBulkProjection:
        """
        Project simulator oxide wt% into the installed MAGEMin DB bulk order.

        FeO/Fe2O3 are MAGEMin's documented total-iron convention:
        ``FeOt`` plus free ``O`` where the DB exposes an O component. Other
        positive components absent from the selected DB order are not hidden:
        they are listed in warnings as documented drops. Unknown component
        names fail before the binary sees a positional vector.
        """
        effective_database = self._effective_database()
        db = str(database or effective_database).lower().strip()
        if db not in self._DB_BULK_ORDERS:
            raise MeltCompositionError(
                f'unknown MAGEMin database {database or effective_database!r}; '
                f'known databases: {", ".join(sorted(self._DB_BULK_ORDERS))}'
            )
        order = self._DB_BULK_ORDERS[db]
        allowed = set(self._MAGEMIN_INPUT_BASIS)
        source: Dict[str, float] = {}
        unknown: List[str] = []
        # FeOt is already MAGEMin's total-iron slot and is folded from
        # ``source`` below. Keep that engine key out of the feedstock alias
        # resolver, where FeOt means total iron expressed as FeO.
        iron_oxide_input = composition_wt_pct
        if 'FeOt' in composition_wt_pct:
            iron_oxide_input = {
                name: amount
                for name, amount in composition_wt_pct.items()
                if name != 'FeOt'
            }
        feo, fe2o3 = iron_oxide_values(iron_oxide_input)
        for component, raw_value in composition_wt_pct.items():
            name = str(component)
            if name in ('FeO', 'Fe2O3'):
                continue
            value = float(raw_value or 0.0)
            if value <= 0.0:
                continue
            if name not in allowed:
                unknown.append(name)
                continue
            source[name] = source.get(name, 0.0) + value
        if unknown:
            raise MeltCompositionError(
                'unprojectable MAGEMin bulk component(s): '
                + ', '.join(sorted(unknown))
            )

        feot = source.pop('FeOt', 0.0) + total_fe(iron_oxide_input)
        excess_o = source.pop('O', 0.0)
        merged: List[str] = []
        if feo > 0.0:
            merged.append('FeO->FeOt+O')
        if fe2o3 > 0.0:
            merged.append('Fe2O3->FeOt+O')

        # Fe2O3 -> FeO-equivalent mass: each Fe2O3 carries 2 Fe;
        # total-iron-as-FeOt reports that iron as 2 FeO formula masses.
        excess_o += fe2o3 * self._EXCESS_O_FROM_FE2O3_FACTOR
        if fe2o3 <= 0.0 and feo > 0.0:
            # FeO key is total-iron inventory (FeO_T), not literal FeO only.
            # Peel buffer O from the FeOt slot so FeOt + O == feo (same
            # mass bookkeeping as the explicit Fe2O3 fold above).
            feo_excess_o = feo * self._EXCESS_O_FROM_FEO_TOTAL_IRON_FACTOR
            excess_o += feo_excess_o
            feot -= feo_excess_o

        if feot > 0.0:
            source['FeOt'] = source.get('FeOt', 0.0) + feot
        if excess_o > 0.0:
            source['O'] = source.get('O', 0.0) + excess_o

        order_set = set(order)
        projected = {
            component: value
            for component, value in source.items()
            if component in order_set and value > 0.0
        }
        dropped = sorted(
            component for component, value in source.items()
            if component not in order_set and value > 0.0
        )
        if not projected:
            detail = f'; dropped: {", ".join(dropped)}' if dropped else ''
            raise MeltCompositionError(
                f'no positive components remain in MAGEMin {db!r} bulk order'
                + detail
            )

        diagnostics: List[str] = []
        if merged:
            diagnostics.append(
                f'MAGEMin: database {db!r} merged '
                + ', '.join(merged)
            )
        if dropped:
            diagnostics.append(
                f'MAGEMin: database {db!r} dropped components outside '
                f'documented bulk order: {", ".join(dropped)}'
            )

        source_sum_wt_pct = sum(float(value) for value in source.values())
        dropped_fractions: List[Tuple[str, float]] = []
        if source_sum_wt_pct > 0.0:
            for component in dropped:
                dropped_fractions.append((
                    component,
                    float(source[component]) / source_sum_wt_pct,
                ))
        return _MAGEMinBulkProjection(
            database=db,
            order=order,
            vector=tuple(float(projected.get(component, 0.0)) for component in order),
            composition_wt_pct={
                component: float(projected[component])
                for component in order
                if component in projected
            },
            warnings=tuple(diagnostics),
            dropped_components=tuple(dropped),
            dropped_component_mass_fractions=tuple(dropped_fractions),
            merged_components=tuple(merged),
            source_sum_wt_pct=source_sum_wt_pct,
            projected_sum_wt_pct=sum(float(value) for value in projected.values()),
        )

    def _domain_gate_oxide_composition(
        self,
        engine_bulk_wt_pct: Mapping[str, float],
        *,
        submitted_oxide_wt_pct: Optional[Mapping[str, float]] = None,
    ) -> Dict[str, float]:
        """Convert the engine FeOt/O slots back to domain-gate oxides.

        When checking the exact source bulk, retain its non-database oxides
        while applying the same iron normalization used for the live engine
        projection.
        """
        domain_oxides = dict(engine_bulk_wt_pct)
        submitted_feot_present = 'FeOt' in domain_oxides
        submitted_feot = float(domain_oxides.pop('FeOt', 0.0))
        submitted_oxygen = float(domain_oxides.pop('O', 0.0))
        if submitted_feot_present:
            submitted_feo, submitted_fe2o3 = iron_oxide_values({
                'FeOt': submitted_feot + submitted_oxygen,
            })
            if submitted_feo > 0.0:
                domain_oxides['FeO'] = (
                    float(domain_oxides.get('FeO', 0.0)) + submitted_feo
                )
            if submitted_fe2o3 > 0.0:
                domain_oxides['Fe2O3'] = (
                    float(domain_oxides.get('Fe2O3', 0.0)) + submitted_fe2o3
                )
        elif submitted_oxygen > 0.0:
            domain_oxides['O'] = submitted_oxygen

        if submitted_oxide_wt_pct is None:
            return domain_oxides

        exact_oxides = dict(submitted_oxide_wt_pct)
        if submitted_feot_present:
            for species in ('FeO', 'Fe2O3', 'FeOt', 'O'):
                exact_oxides.pop(species, None)
            for species in ('FeO', 'Fe2O3'):
                if species in domain_oxides:
                    exact_oxides[species] = domain_oxides[species]
        return exact_oxides

    def _submitted_bulk_and_domain_verdict(
        self,
        source_projection: MeltOxideProjection,
        *,
        species_formula_registry: Optional[Mapping[str, Any]] = None,
        submitted_oxide_wt_pct: Optional[Mapping[str, float]] = None,
        projected_retry: bool = False,
        refuse_source: bool = False,
    ) -> tuple[
        Optional[_MAGEMinBulkProjection],
        tuple[bool, List[str], str | None],
        Optional[MeltOxideProjection],
        str | None,
    ]:
        """Build the solver bulk and gate that same projected bulk."""
        source_dropped = dict(source_projection.dropped_mass_kg_by_species)
        if source_dropped or refuse_source:
            return (
                None,
                _validate_magemin_projection_with_reason(
                    source_projection.oxide_wt_pct,
                    dropped_mass_kg_by_species=source_dropped,
                ),
                None,
                None,
            )

        bulk_input = (
            source_projection.oxide_wt_pct
            if submitted_oxide_wt_pct is None
            else submitted_oxide_wt_pct
        )
        if not bulk_input:
            return (
                None,
                _validate_magemin_projection_with_reason({}),
                None,
                None,
            )

        try:
            bulk_projection = self._build_db_bulk_projection(bulk_input)
        except MeltCompositionError as exc:
            return (
                None,
                (
                    False,
                    [f'MAGEMin bulk projection failed: {exc}'],
                    COMPOSITION_PROJECTED,
                ),
                None,
                None,
            )

        # Preserve the threshold decision from the submitted bulk even when
        # the solver retries with its normalized projection. The retry bulk
        # is the exact evaluated input below; this reason records whether the
        # original request crossed the reviewed projection threshold.
        projection_threshold_reason = None
        if bulk_projection.dropped_components:
            from simulator.composition_projection import (
                _projected_liquidus_refusal_reason,
            )

            projection_notice = {
                'dropped_components': [
                    {
                        'component': species,
                        'mass_fraction': mass_fraction,
                    }
                    for species, mass_fraction
                    in bulk_projection.dropped_component_mass_fractions
                ],
            }
            projection_threshold_reason = (
                _projected_liquidus_refusal_reason(projection_notice)
            )
        if projected_retry and submitted_oxide_wt_pct is None:
            if bulk_projection.dropped_components:
                bulk_projection = self._build_db_bulk_projection(
                    bulk_projection.composition_wt_pct
                )
        if bulk_projection.dropped_components:
            return (
                bulk_projection,
                (
                    False,
                    list(bulk_projection.warnings),
                    COMPOSITION_PROJECTED,
                ),
                None,
                projection_threshold_reason,
            )

        # The exact submitted bulk represents iron as FeOt+O. Fold that pair
        # through the shared alias resolver for the domain gate while leaving
        # the engine vector untouched.
        submitted_oxides = self._domain_gate_oxide_composition(
            bulk_projection.composition_wt_pct
        )
        domain_projection = project_melt_to_oxide_projection(
            composition_kg=submitted_oxides,
            composition_mol=None,
            oxide_basis=self._MAGEMIN_INPUT_BASIS,
            species_formula_registry=species_formula_registry,
        )
        dropped_mass = dict(source_dropped)
        dropped_mass.update(domain_projection.dropped_mass_kg_by_species)
        verdict = _validate_magemin_projection_with_reason(
            domain_projection.oxide_wt_pct,
            dropped_mass_kg_by_species=dropped_mass,
        )
        return (
            bulk_projection,
            verdict,
            domain_projection,
            projection_threshold_reason,
        )

    @staticmethod
    def _qfm_logfo2_oneill(temperature_C: float) -> float:
        """Convert Celsius to Kelvin and evaluate the O'Neill QFM fit."""
        T_K = float(temperature_C) + CELSIUS_TO_KELVIN_OFFSET
        return oneill_qfm_log10_fO2_bar(T_K)

    def _resolve_buffer(
        self, *, temperature_C: float, fO2_log: float,
    ) -> Tuple[str, float, List[str]]:
        """
        Translate the caller's absolute log10(fO2) into a MAGEMin
        ``(buffer_name, buffer_n, warnings)`` triple.

        The simulator carries absolute log10(fO2); MAGEMin's CLI takes a
        named buffer name PLUS a numeric ``buffer_n`` offset (the same
        ΔQFM idiom used elsewhere in this codebase) — see MAGEMin's
        ``examples/MAGEMin_C_single_point_with_buffer.jl`` and the
        ``pp_min_function.c`` Gibbs-energy correction
        ``z_b.T * 0.019145 * gv.buffer_n``. This method computes only an
        initial offset, ``delta = fO2_log - QFM(T)``. The subprocess path
        corrects against native readback and verifies buffer participation;
        this external-reference estimate cannot establish an honour verdict.

        An explicit ``fO2_buffer`` config (one of the legacy named
        buffers ``qfm``, ``mw``, ``qif``, ``nno``, ``hm``, ``cco``)
        overrides the offset-translation path and is passed through
        with ``buffer_n=0.0`` for backwards compatibility — the
        substitution warning still names the buffer so callers can
        spot mismatches. Today only ``qfm`` has an initial-reference estimate
        here; configuring any other buffer keeps the legacy "named
        buffer only" behaviour but is flagged as a warning so the
        caller knows their absolute fO2 was NOT honoured.

        Returns:
            (buffer_name, buffer_n, warnings)
            - buffer_name: one of ``_BUFFER_CHOICES``
            - buffer_n: numeric offset for ``--buffer_n=...``
            - warnings: human-readable lines that ``equilibrate`` must
              surface on the EquilibriumResult so the caller cannot
              miss the substitution.
        """
        configured = self._config.get('fO2_buffer')
        warnings_out: List[str] = []
        if configured is not None:
            name = str(configured).lower().strip()
            if name not in self._BUFFER_CHOICES:
                warnings_out.append(
                    f'MAGEMin: unknown fO2_buffer {configured!r}; '
                    'falling back to qfm with offset translation'
                )
                name = DEFAULT_MAGEMIN_FO2_BUFFER
            if name == DEFAULT_MAGEMIN_FO2_BUFFER:
                # An explicit qfm config still benefits from offset
                # translation against the caller's fO2_log.
                buffer_n = float(fO2_log) - self._qfm_logfo2_oneill(temperature_C)
                warnings_out.append(
                    f'MAGEMin: translated absolute fO2_log={fO2_log:.4f} at '
                    f'{temperature_C:.2f} C to --buffer=qfm '
                    f'--buffer_n={buffer_n:.4f} '
                    '(PySulfSat Oneill linearisation; initial offset)'
                )
                return DEFAULT_MAGEMIN_FO2_BUFFER, buffer_n, warnings_out
            warnings_out.append(
                f'MAGEMin: configured fO2_buffer={name!r} has no offset '
                f'calibration in this adapter; passing --buffer={name} '
                f'with --buffer_n=0 so the absolute fO2_log={fO2_log:.4f} '
                'requires native readback to establish honour'
            )
            return name, 0.0, warnings_out

        # Default path: translate fO2_log into qfm + offset.
        buffer_n = float(fO2_log) - self._qfm_logfo2_oneill(temperature_C)
        warnings_out.append(
            f'MAGEMin: translated absolute fO2_log={fO2_log:.4f} at '
            f'{temperature_C:.2f} C to --buffer={DEFAULT_MAGEMIN_FO2_BUFFER} '
            f'--buffer_n={buffer_n:.4f} '
            '(PySulfSat Oneill linearisation; initial offset)'
        )
        return DEFAULT_MAGEMIN_FO2_BUFFER, buffer_n, warnings_out

    def _fo2_operating_point(
        self,
        requested: float,
        native: Any,
        buffer_present: bool,
        *,
        database: str | None = None,
        bulk_components: Mapping[str, float] | None = None,
    ) -> Dict[str, Any]:
        solved = finite_float(native)
        database_name = (
            str(database or self._database).lower().strip()
        )
        carriers = self._DB_FO2_REDOX_CARRIERS.get(database_name)
        if carriers is not None and bulk_components is not None:
            carrier_amounts = [
                finite_float(bulk_components.get(name, 0.0))
                for name in carriers
            ]
            # d-422: Oxygen chemical potential is undefined without an
            # active-database redox carrier, so phase equilibrium is
            # independent of fO2. The Fe-free MgO-SiO2 binary is the sanity
            # case: no FeOt or O means its absent QFM phase and arbitrary
            # native readback cannot show that the solve failed or used
            # another fO2.
            if all(amount == 0.0 for amount in carrier_amounts):
                return {
                    'requested_fO2_log': requested,
                    'buffer_phase_present': buffer_present,
                    'fo2_indeterminate_no_redox_carrier': {
                        'database': database_name,
                        'requested_fO2_log': requested,
                        'native_readback_fO2_log': solved,
                        'buffer_phase_present': buffer_present,
                    },
                }
        delta = None if solved is None else solved - requested
        honoured = (
            buffer_present and delta is not None
            and abs(delta) <= _MAGEMIN_FO2_TOL_DEX
        )
        diagnostics = {
            'requested_fO2_log': requested, 'solved_fO2_log': solved,
            'buffer_phase_present': buffer_present, 'fO2_clamped': not honoured,
            'authoritative_for_requested_conditions': honoured,
            'authoritative_for_solved_conditions': solved is not None and buffer_present,
        }
        if not honoured:
            engine_not_converged = solved is None or not buffer_present
            diagnostics.update({
                'operating_point_clamped': True,
                'backend_status': (
                    'not_converged' if engine_not_converged else 'out_of_domain'
                ),
                'backend_status_reason': (
                    'engine_not_converged'
                    if engine_not_converged
                    else 'clamped_operating_point'
                ),
                'fO2_control_notice': {
                    'requested_fO2_log': requested, 'native_fO2_log': solved,
                    'delta_log10': delta, 'buffer_phase_present': buffer_present,
                    'reason': 'native fO2 or buffer does not honour requested controls',
                },
            })
            if engine_not_converged:
                diagnostics['backend_failure_disposition'] = 'numerical'
        return diagnostics

    @staticmethod
    def _read_subprocess_fo2(
        stdout: str, matlab_text: str, buffer_name: str,
    ) -> Tuple[Optional[float], bool]:
        # Native solved chemical potential, never the commanded buffer offset:
        # MAGEMin src/dump_function.c:1514, output/_matlab_output.txt.
        match = re.search(r'^\s*log10\(fO2\)\s+(\S+)', matlab_text, re.MULTILINE)
        native = finite_float(match[1]) if match else None
        phase_rows = re.findall(r'^\s*Phase\s*:\s*(.*)$', stdout, re.MULTILINE)
        present = bool(phase_rows and buffer_name in phase_rows[-1].split())
        return native, present

    @staticmethod
    def _parse_subprocess_stdout(
        stdout: str, *, metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Dict[str, float]]:
        """
        Parse the compact MAGEMin ``--Verb=0`` ``Phase :`` / ``Mode :``
        block.

        The binary prints, e.g.::

             Phase :       ol      liq      spl      qfm
             Mode  :  0.02491  0.96156  0.00213  0.01140

        Mode values are mass fractions of the system.  The buffer
        pseudo-phase (any name in ``_BUFFER_CHOICES``) is dropped — it is
        a control row, not a material phase.  Closure is decided only by
        ``_close_printed_mode_vector``: green's 1e-4 rows stay raw, a
        sum or token excess up to 1e-3 is renormalised onto a
        ``mode_vector_renormalised`` notice, and a wider token or sum
        is a typed refusal.  See ``_MODE_RENORMALISE_CAP``.
        Returns ``{phase: {'mass_kg': fraction}}`` on a unit-mass basis
        (the adapter only needs relative masses for ``liquid_fraction``
        and modal parity).
        """
        phase_line: Optional[str] = None
        mode_line: Optional[str] = None
        for line in stdout.splitlines():
            stripped = line.strip()
            if stripped.startswith('Phase :') or stripped.startswith('Phase:'):
                phase_line = stripped.split(':', 1)[1]
            elif stripped.startswith('Mode :') or stripped.startswith('Mode:'):
                mode_line = stripped.split(':', 1)[1]
            elif stripped.startswith('Mode  :'):
                mode_line = stripped.split(':', 1)[1]
        if phase_line is None or mode_line is None:
            return {}

        names = phase_line.split()
        values = mode_line.split()
        if not names or len(names) != len(values):
            return {}

        # Closure has one decision, in ``_close_printed_mode_vector``.
        # The Mass residual is parsed so a renormalised row can record it.
        # It is not passed into that decision.
        mass_residual = _parse_magemin_mass_residual(stdout)
        kind, parsed_modes, raw_rows, raw_sum = _close_printed_mode_vector(
            names, values,
        )
        renormalise = kind == 'renormalised'
        if metadata is not None:
            metadata['phase_names'] = tuple(names)
            metadata['solver_status'] = _parse_magemin_solver_status(stdout)
            mode_fractions: Dict[str, float] = {}
            for name, fraction in parsed_modes:
                mode_fractions[name] = fraction
            metadata['mode_fractions'] = mode_fractions
            if renormalise:
                raw_tokens = [
                    {'phase': name, 'raw_token': raw}
                    for name, _token, raw, _fraction in raw_rows
                ]
                token_text = ', '.join(
                    f'{name}={raw!r}'
                    for name, _token, raw, _fraction in raw_rows
                )
                if mass_residual is None:
                    residual_note = 'Mass residual not printed'
                else:
                    residual_note = (
                        f'Mass residual {float(mass_residual):.6g}'
                    )
                metadata['mode_token_notices'] = ({
                    'type': 'typed_notice',
                    'kind': 'mode_vector_renormalised',
                    'raw_tokens': raw_tokens,
                    'raw_sum': float(raw_sum),
                    'bound': float(_MODE_RENORMALISE_CAP),
                    'mass_residual': (
                        None if mass_residual is None else float(mass_residual)
                    ),
                },)
                metadata['mode_token_diagnostics'] = (
                    'MAGEMin Mode vector was renormalised to 1 '
                    f'within abs tolerance {float(_MODE_RENORMALISE_CAP):.6g} '
                    f'(raw sum {float(raw_sum):.9g}; {residual_note}; '
                    f'raw tokens: {token_text})',
                )

        phases: Dict[str, Dict[str, float]] = {}
        for name, fraction in parsed_modes:
            if name.lower() in MAGEMinBackend._BUFFER_CHOICES:
                continue  # buffer control row, not a phase
            if fraction <= 0.0:
                continue
            # MAGEMin can emit multiple phase instances with one name; retain
            # their combined system mass fraction instead of the last row.
            phases.setdefault(name, {'mass_kg': 0.0})['mass_kg'] += fraction
        return phases

    @staticmethod
    def _parse_subprocess_native_activities(matlab_text: str) -> Dict[str, float]:
        from engines.magemin.domain import MAGEMIN_NATIVE_MELT_ACTIVITIES

        parsed: Dict[str, float] = {}
        for field, _polymorph in MAGEMIN_NATIVE_MELT_ACTIVITIES.values():
            match = re.search(
                rf'^\s*{re.escape(field)}\s+([^\s,;]+)',
                matlab_text,
                re.MULTILINE,
            )
            if match is not None:
                try:
                    parsed[field] = float(match.group(1))
                except ValueError:
                    parsed[field] = math.nan
        return parsed

    @staticmethod
    def _parse_subprocess_iterations(stdout: str) -> Optional[int]:
        matches = re.findall(r'\((\d+) iterations,', stdout)
        return int(matches[-1]) if matches else None

    # ------------------------------------------------------------------
    # Pure-phase standard-state properties (diagnostic accessor)
    # ------------------------------------------------------------------
    #
    # This path never touches equilibrate(): it runs the binary with
    # --Verb=1 --out_matlab=1. The dump guards bulk echo and reports native fO2.
    #
    # G, S, Cp and H are one object: the pure endmember.  G is the Verb=1
    # pre-minimisation gbase (kJ per mol of the printed formula; Holland-
    # Powell apparent Gibbs energy, elements referenced at 298.15 K only),
    # ``G_J = gbase_kJ * 1000 / divisor``.  The opx ``en`` endmember is
    # Mg2Si2O6, so divisor=2 puts every property on the MgSiO3 basis.
    # S = -dG/dT, Cp = -T d²G/dT² and H = G + T*S are central differences
    # of that same G at T±δ.  They are derived, not the equilibrium-
    # assemblage row (that row is a slightly impure solution: MAGEMin
    # substitutes trace oxides, and its S/H do not match this G).  Because
    # the derivative does not need the phase to be stable, en/crst/trd and
    # metastable quartz return S/Cp/H too.  A stencil across the quartz
    # lambda is flagged, not dropped.

    def pure_phase_properties(
        self,
        phase_id: str,
        *,
        temperature_K: float,
        pressure_bar: float,
    ) -> PurePhaseProperties:
        """G/S/Cp/H of one named phase at (T, P) from the MAGEMin binary.

        ``phase_id`` is an ig-database symbol: ``fo`` (olivine endmember),
        ``per`` (ferropericlase endmember), ``en`` (orthopyroxene endmember,
        Mg2Si2O6 basis), the pure phases ``q`` / ``crst`` / ``trd`` /
        ``cor`` / ``and`` / ``ky`` / ``sill`` / ``ru`` / ``sph``, or the
        solution endmembers ``an`` (fsp), ``cats`` / ``jd`` (cpx),
        ``gr`` / ``py`` (g), and ``mont`` (ol). There is no plain spinel id.
        Cold subprocess: same binary and slot discipline as the production
        subprocess bridge; equilibrate() is untouched.
        """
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
        database = self._effective_database()
        if database != 'ig':
            raise PurePhaseUnsupportedDatabaseError(
                f'pure-phase map verified for db=ig only; loaded {database!r}'
            )
        spec = _MAGEMIN_PURE_PHASES.get(str(phase_id))
        if spec is None:
            raise PurePhaseUnknownSymbolError(
                f'unknown ig pure-phase id {phase_id!r}; known: '
                f'{sorted(_MAGEMIN_PURE_PHASES)}'
            )
        if (
            not self._available
            or self._bridge != 'subprocess'
            or self._binary_path is None
        ):
            raise PurePhaseAccessError(
                'MAGEMin pure-phase query requires the subprocess bridge '
                '(initialized binary); equilibrate warm-pool requests carry '
                'only equilibrate payloads'
            )

        if temperature_K <= _MAGEMIN_FD_DELTA_K:
            raise ValueError(
                'pure_phase temperature_K must exceed the '
                f'{_MAGEMIN_FD_DELTA_K:g} K finite-difference half-width; '
                f'got {temperature_K!r}'
            )
        # Production conversion: bar -> GPa -> kbar.  1 bar = 1e-3 kbar.
        # (bar * 1e-4 is 10x low; --Pres takes kbar.)
        pressure_kbar = self._GPa_to_kbar(self._pressure_bar_to_GPa(pressure_bar))

        def endmember_g_j(temperature_K_query: float) -> Tuple[float, List[str]]:
            stdout, matlab_text, notes = self._run_pure_phase_probe(
                bulk_wt_ig=dict(spec.bulk_wt_pct),
                temperature_C=temperature_K_query - CELSIUS_TO_KELVIN_OFFSET,
                pressure_kbar=pressure_kbar,
            )
            _assert_magemin_bulk_echo(spec.bulk_wt_pct, matlab_text)
            _check_magemin_solver_status(stdout, notes)
            g_kJ = _magemin_endmember_gbase_kJ(spec, stdout, notes)
            return g_kJ * 1000.0 / spec.formula_divisor, notes

        delta = _MAGEMIN_FD_DELTA_K
        g_low, notes_low = endmember_g_j(temperature_K - delta)
        g_mid, notes = endmember_g_j(temperature_K)
        g_high, notes_high = endmember_g_j(temperature_K + delta)
        for note in (*notes_low, *notes_high):
            if note not in notes:
                notes.append(note)

        # Central differences of the pure-endmember G.  Derived, never
        # stamped as a printed assemblage column.
        s_j = -(g_high - g_low) / (2.0 * delta)
        cp_j = -float(temperature_K) * (g_high - 2.0 * g_mid + g_low) / (
            delta * delta
        )
        h_j = g_mid + float(temperature_K) * s_j
        for name, value in (('S', s_j), ('Cp', cp_j), ('H', h_j)):
            if not math.isfinite(value):
                raise PurePhaseAccessError(
                    f'MAGEMin endmember finite difference for {name} of '
                    f'{spec.endmember!r} is not finite ({value!r}); '
                    'refusing derived properties'
                )
        derived = (
            'S/Cp/H are central differences of the pure-endmember gbase '
            f'(delta={delta:g} K): S=-dG/dT, Cp=-T d2G/dT2, H=G+T*S; '
            'not the equilibrium-assemblage row'
        )
        if derived not in notes:
            notes.append(derived)
        lambda_note = _lambda_stencil_warning(spec.endmember, temperature_K)
        if lambda_note is not None and lambda_note not in notes:
            notes.append(lambda_note)

        return PurePhaseProperties(
            engine='magemin',
            phase_id=str(phase_id),
            host_phase=spec.host_phase,
            polymorph=spec.polymorph,
            formula=spec.formula,
            formula_basis=spec.formula_basis,
            database='ig (Holland et al. 2018 -> Green et al. 2024; THERMOCALC ds6 family)',
            gibbs_convention=GIBBS_CONVENTION_APPARENT_298,
            temperature_K=float(temperature_K),
            pressure_bar=float(pressure_bar),
            G_J_mol=g_mid,
            S_J_K_mol=s_j,
            Cp_J_K_mol=cp_j,
            H_J_mol=h_j,
            absences=(),
            warnings=tuple(notes),
        )

    def _run_pure_phase_probe(
        self,
        *,
        bulk_wt_ig: Mapping[str, float],
        temperature_C: float,
        pressure_kbar: float,
    ) -> Tuple[str, str, List[str]]:
        """Run the binary through the shared native-activity argv builder.

        Returns (stdout, matlab_output_text, buffer_warnings).
        """
        if self._binary_path is None:
            raise PurePhaseAccessError('MAGEMin binary path not resolved')

        database = self._effective_database()
        order = self._DB_BULK_ORDERS[database]
        vector = [float(bulk_wt_ig.get(name, 0.0)) for name in order]
        projection = _MAGEMinBulkProjection(
            database=database,
            order=tuple(order),
            vector=tuple(vector),
            composition_wt_pct=dict(zip(order, vector)),
            warnings=(),
        )
        args, _buffer_name, _buffer_n, buffer_warnings = (
            self._build_magemin_subprocess_args(
                bulk_projection=projection,
                temperature_C=temperature_C,
                pressure_kbar=pressure_kbar,
                fO2_log=-9.0,
                capture_native_activities=True,
            )
        )
        timeout_s = float(self._config.get('timeout_s', 60.0))
        try:
            with _magemin_subprocess_slot(timeout_s):
                with tempfile.TemporaryDirectory() as tmpdir:
                    completed = subprocess.run(  # noqa: S603 - adapter-built
                        args,
                        cwd=tmpdir,
                        capture_output=True,
                        text=True,
                        timeout=timeout_s,
                        check=False,
                        env=_magemin_subprocess_env(),
                    )
                    matlab_path = (
                        Path(tmpdir) / 'output' / '_matlab_output.txt'
                    )
                    matlab_text = (
                        matlab_path.read_text() if matlab_path.exists() else ''
                    )
        except subprocess.TimeoutExpired as exc:
            raise PurePhaseAccessError(
                f'MAGEMin binary timed out after {timeout_s:g}s'
            ) from exc
        except OSError as exc:
            raise PurePhaseAccessError(
                f'MAGEMin binary could not be executed: {exc}'
            ) from exc
        if completed.returncode != 0:
            stderr = (completed.stderr or '').strip()
            raise PurePhaseAccessError(
                f'MAGEMin binary exited {completed.returncode}: '
                f'{stderr or "no stderr"}'
            )
        if not matlab_text:
            raise PurePhaseAccessError(
                'MAGEMin produced no output/_matlab_output.txt '
                '(out_matlab=1); cannot verify the bulk echo'
            )
        # The builder returns a tuple. The readback below appends notices.
        buffer_warnings = list(buffer_warnings)
        native_log, buffer_present = self._read_subprocess_fo2(
            completed.stdout or '', matlab_text, _buffer_name,
        )
        # This accessor reads pre-minimisation standard-state endmember G,
        # not an equilibrium at -9. Preserve the native control failure as
        # a notice rather than certifying the probe's arbitrary redox input.
        control = self._fo2_operating_point(-9.0, native_log, buffer_present)
        buffer_warnings.append(
            f'MAGEMin pure-phase native fO2 readback: {control}'
        )
        if (
            _buffer_name == 'qfm'
            and _oneill_qfm_outside_reference_band(
                temperature_C + CELSIUS_TO_KELVIN_OFFSET
            )
        ):
            buffer_warnings.append(
                'out_of_certified_band: QFM initial-offset reference is '
                f'extrapolated at {temperature_C + CELSIUS_TO_KELVIN_OFFSET:g} K; '
                'the native endmember temperature was not clamped'
            )
        return completed.stdout or '', matlab_text, list(buffer_warnings)

    # ------------------------------------------------------------------
    # Composition projection / result parsing
    # ------------------------------------------------------------------

    def _populate_result(
        self, result: EquilibriumResult, raw: Any
    ) -> None:
        """
        Marshal MAGEMin output into ``EquilibriumResult``.

        Tolerates several common output shapes — dict, object with
        ``.phases`` / ``.ph_frac`` / ``.bulk_M`` attributes (the
        documented MAGEMin output struct), and to_dict-style wrappers.

        TODO(magemin): pin to the documented output struct once the
        upstream Python entry point is stable.  Today this is a
        best-effort projection.
        """
        repair_notices: List[str] = []
        (
            phases_present,
            phase_masses_kg,
            phase_compositions,
            liquid_fraction,
            liquid_composition_wt_pct,
        ) = self._phase_assemblage_payload(
            raw,
            repair_notices=repair_notices,
        )
        result.phases_present.extend(phases_present)
        result.phase_masses_kg.update(phase_masses_kg)
        result.phase_compositions.update(phase_compositions)
        result.liquid_fraction = liquid_fraction
        if liquid_composition_wt_pct:
            result.liquid_composition_wt_pct = liquid_composition_wt_pct
        result.warnings.extend(repair_notices)

    def _phase_assemblage_payload(
        self,
        raw: Any,
        *,
        repair_notices: List[str] | None = None,
    ) -> Tuple[
        List[str],
        Dict[str, float],
        Dict[str, Dict[str, float]],
        float,
        Dict[str, float],
    ]:
        if raw is None:
            raise MeltCompositionError('zero_total_phase_mass')

        phases = self._extract_phases(
            raw,
            repair_notices=repair_notices,
        )
        liquid_fraction = liquid_fraction_from_phase_masses({
            name: mass_kg for name, mass_kg, _ in phases
        })
        if liquid_fraction is None:
            raise MeltCompositionError('zero_total_phase_mass')

        liquid_phase_names = ('liq', 'liquid', 'LIQUID', 'melt', 'Melt')
        phases_present: List[str] = []
        phase_masses_kg: Dict[str, float] = {}
        phase_compositions: Dict[str, Dict[str, float]] = {}
        liquid_composition: Dict[str, float] = {}

        for name, mass_kg, composition_wt_pct in phases:
            mass = float(mass_kg)
            if mass <= 0:
                continue
            phases_present.append(name)
            phase_masses_kg[name] = mass
            if composition_wt_pct:
                phase_compositions[name] = composition_wt_pct
            if name in liquid_phase_names or name.lower().startswith('liq'):
                if composition_wt_pct:
                    liquid_composition = composition_wt_pct

        return (
            phases_present,
            phase_masses_kg,
            phase_compositions,
            liquid_fraction,
            liquid_composition,
        )

    @staticmethod
    def _extract_phases(
        raw: Any,
        *,
        repair_notices: List[str] | None = None,
    ) -> List[Tuple[str, Any, Dict[str, float]]]:
        """
        Convert the upstream phase block into a list of
        ``(name, mass_kg, composition_wt_pct)`` triples.
        """
        if isinstance(raw, dict):
            phases_block = (
                raw.get('phases')
                or raw.get('ph')
                or raw.get('ph_frac')
                or {}
            )
        else:
            phases_block = (
                getattr(raw, 'phases', None)
                or getattr(raw, 'ph_frac', None)
                or {}
            )

        output: List[Tuple[str, float, Dict[str, float]]] = []
        if isinstance(phases_block, dict):
            for name, state in phases_block.items():
                mass_kg = MAGEMinBackend._extract_mass_kg(state)
                composition = MAGEMinBackend._extract_phase_composition(
                    state,
                    phase=str(name),
                    repair_notices=repair_notices,
                )
                output.append((str(name), mass_kg, composition))
        return output

    @staticmethod
    def _extract_mass_kg(state: Any) -> Any:
        if isinstance(state, (int, float)):
            return state
        if isinstance(state, dict):
            for key in ('mass_kg', 'mass', 'm', 'amount_kg'):
                if key in state:
                    value = state[key]
                    # Present key with None is the same unparseable class as a
                    # missing key — typed refuse, do not return None for a
                    # later TypeError on float(None). Non-finite numeric mass
                    # still flows to LiquidFractionInvalidError downstream.
                    if value is None:
                        raise MeltCompositionError(
                            'unparseable_phase_mass: '
                            f'{key!r} is None; refusing mass=0.0'
                        )
                    return value
            # Unrecognized mass key is not proof of zero phase mass — that
            # would freeze liquid_fraction and hold species in the melt.
            raise MeltCompositionError(
                'unparseable_phase_mass: no recognized mass key in '
                f'{sorted(state.keys())!r}; refusing mass=0.0'
            )
        for attr in ('mass_kg', 'mass', 'm', 'amount_kg'):
            value = getattr(state, attr, None)
            if value is not None:
                return value
        raise MeltCompositionError(
            f'unparseable_phase_mass: no mass attribute on {type(state).__name__}; '
            'refusing mass=0.0'
        )

    @staticmethod
    def _extract_phase_composition(
        state: Any,
        *,
        phase: str = 'unknown',
        repair_notices: List[str] | None = None,
    ) -> Dict[str, float]:
        if isinstance(state, dict):
            comp = (
                state.get('composition_wt_pct')
                or state.get('composition')
                or state.get('comp')
            )
        else:
            comp = (
                getattr(state, 'composition_wt_pct', None)
                or getattr(state, 'composition', None)
                or getattr(state, 'comp', None)
            )
        if not isinstance(comp, dict):
            return {}
        out: Dict[str, float] = {}
        for species, value in comp.items():
            try:
                v = float(value)
            except (TypeError, ValueError):
                continue
            if not v > 0.0:
                if repair_notices is not None:
                    reason = 'nonfinite' if not math.isfinite(v) else 'nonpositive'
                    repair_notices.append(
                        'SR16:magemin_phase_composition_repaired '
                        f'producer=MAGEMin field=phase_compositions '
                        f'phase={phase!r} oxide={str(species)!r} '
                        f'action=dropped reason={reason}'
                    )
                continue
            out[str(species)] = v
        return out

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _warn(self, message: str) -> None:
        if message not in self._warnings:
            self._warnings.append(message)
