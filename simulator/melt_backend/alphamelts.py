"""
AlphaMELTS Backend
==================

Wraps alphaMELTS for thermodynamic equilibrium calculations via:

1. Subprocess transport when available: write .melts files, run binary, parse
   stdout/tables
2. PetThermoTools Python API discovery fallback

PetThermoTools 0.4.5 schema verified from installed source:

* import package: ``petthermotools``; distribution: ``petthermotools``.
* compiled MELTS payload is the separate ``meltsdynamic.MELTSdynamic`` loader.
* single equilibrium entry point is ``equilibrate_MELTS(...)``; it returns
  ``(Results, Affinity)`` where ``Results`` contains ``Conditions``, phase
  composition tables, and ``<phase>_prop`` tables.
* ``fO2_offset`` is a delta from ``fO2_buffer``. The simulator's absolute
  ``fO2_log`` is not passed as an offset.
* When a result supplies both ``mu`` and ``mu0``, convert to activity as
  ``a_i = exp((mu_i - mu_i0) / RT)`` via ``activity_from_chem_potential``.
  ``_extract_activity_mapping`` also returns activity from
  ``melt_oxide_activities``, liquid activity tables, ``activity_coefficients``
  times oxide mole fraction, or liquid ``*_prop`` activity fields; the
  ``mu``/``mu0`` converter in ``_extract_activities_from_chemical_potentials``
  runs only after those paths return empty.
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib
import importlib.metadata
import logging
import math
import multiprocessing
import os
import re
import resource
import selectors
import signal
import struct
import subprocess
import tempfile
import time
import traceback
import warnings
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import product
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from engines.alphamelts.domain import (
    _canonical_oxide_activity_map_with_notices,
    canonical_melt_oxide_activity_name,
)
from engines.alphamelts.petthermo import (
    _PetThermoToolsExternalCallFailure,
    _PetThermoToolsUnavailable,
)
from engines.domain_reason import OutOfDomainReason, reason_value
from engines.engine_commissioning import (
    assess_engine_commissioning,
)
from simulator.accounting.formulas import (
    ATOMIC_WEIGHTS_G_PER_MOL,
    resolve_species_formula,
)
from simulator.chemistry.melt_activity import (
    melt_oxide_activity,
    melt_oxide_activity_coefficient,
)
from simulator.config import (
    DEFAULT_ALPHAMELTS_MODEL,
    resolve_alphamelts_python_api_model,
    resolve_alphamelts_subprocess_settings,
)
from simulator.melt_backend.base import (
    EquilibriumResult,
    FO2_GAS_ONLY_NOTICE,
    LiquidFractionInvalidError,
    MELTS_CARRIED_COMPONENT_MIN_WT_PCT,
    MeltBackend,
    MeltBackendError,
    REDOX_MODE_NOT_AN_INPUT,
    RealBackendAuthority,
    RealBackendFamily,
    fo2_gas_only_diagnostic,
    imposed_absolute_fo2_without_iron_couple,
    liquid_fraction_from_phase_masses,
    other_redox_without_iron_couple_refusal,
    signal_is_binary_fault,
)
from simulator.engine_pool import (
    EngineWorkerRemoteError,
    EngineWorkerTimeout,
    WarmEngineWorker,
)
from simulator.melt_backend.alphamelts_contract import (
    AlphaMELTSSubprocessRunMode,
)
from simulator.melt_backend.vaporock import VapoRockBackend
from simulator.environment import (
    DEFAULT_VACUUM_FLOOR_BAR,
    vacuum_floor_bar_for_environment,
)
from simulator.feedstock_composition import (
    _TOTAL_IRON_AS_FEO_KEYS,
    iron_oxide_values,
    total_fe,
)
from simulator.fe_redox import RedoxState, normalize_redox_state
from simulator.alphamelts_reference_pressure import (
    ALPHAMELTS_PYTHON_MIN_PRESSURE_BAR,
    alphamelts_effective_pressure_policy,
)
from simulator.melt_backend.liquidus import (
    DEFAULT_LIQUIDUS_FINDER_BUDGET_S,
    EquilibriumCrystallizationPathResult,
    LiquidFractionPathPoint,
    _equilibrium_path_from_cooling,
    LiquidusSampleError,
    LiquidusSolidusResult,
    find_liquidus_solidus_by_fraction,
    liquidus_sample_error_from_exception,
)
from simulator.melt_backend.melt_envelope import melt_extrapolation_diagnostic
from simulator.gate_engine import (
    _GateEngineCpuBudgetExceeded,
    _GateEngineCpuMeasurementUnavailable,
    _GateEngineEnvironmentRefusal,
    _GateEngineWatchdogTimeout,
    process_cpu_seconds,
    reaped_child_cpu_seconds_since,
    run_gate_engine_with_watchdog_retries,
)
from simulator.physical_constants import (
    CELSIUS_TO_KELVIN_OFFSET,
    GAS_CONSTANT,
    PA_PER_BAR,
)
from simulator.scalar_boundary import is_declared_real_scalar
from simulator.melt_regime import MeltRegime, melt_regime
from simulator.yaml_cache import load_cached_safe_yaml


logger = logging.getLogger(__name__)


def _ambient_calc_mode() -> str | None:
    environment = os.environ
    return environment.get("ALPHAMELTS_CALC_MODE")


# Liquidus seed is a search start, not a domain gate.
ALPHAMELTS_LIQUIDUS_SEED_TEMPERATURE_C = 800.0
# t-894: public alias of data/engine_commissioning.yaml
# alphamelts.temperature_K.certified minimum 1073.15 K.
# Derivation: T_C = T_K − 273.15, so 1073.15 − 273.15 = 800 exactly.
# IEEE-754 subtraction of those two floats is 800.0000000000001; store
# the Celsius pin as the exact literal. Was used as a pre-equilibrate
# refusal in _equilibrate_subprocess. Certified-band T is now notice+run;
# this name stays so importers keep the published number. Do not restore
# a hard refusal on this constant.
ALPHAMELTS_SUBPROCESS_MIN_TEMPERATURE_C = 800.0
ALPHAMELTS_SUBPROCESS_MIN_PRESSURE_BAR = 1.0
# 20s is the established per-solve subprocess budget; bracket searches apply
# it independently to each native call rather than treating it as a run budget.
ALPHAMELTS_DEFAULT_TIMEOUT_S = 20.0
# tools/measure_gate_engine_cpu.py measured 3755 AlphaMELTS gate steps on
# Mac-Studio-256-3 (2026-12-05): the legitimate maximum was 0.328 CPU-s; the
# three full-lunar runaways were 321.3, 1640.0 and 1712.7 CPU-s. This 20 CPU-s
# guard is 61x above legitimate work and 16x below the smallest runaway.
# CPU time is user+system summed across threads; wall time is only the 10x
# hang watchdog.
ALPHAMELTS_GATE_STEP_CPU_BUDGET_S = ALPHAMELTS_DEFAULT_TIMEOUT_S
ALPHAMELTS_GATE_STEP_WATCHDOG_S = 10 * ALPHAMELTS_GATE_STEP_CPU_BUDGET_S
# tools/measure_gate_engine_cpu.py measured 81 AlphaMELTS gate paths on
# Mac-Studio-256-3 (2026-12-05): the legitimate maximum was 2.482 CPU-s; the
# three full-lunar runaways were 323.9, 1642.5 and 1715.3 CPU-s. The existing
# 1800 CPU-s aggregate guard is about 726x above legitimate work. Wall time
# is only the named 10x hang watchdog.
ALPHAMELTS_GATE_PATH_CPU_BUDGET_S = DEFAULT_LIQUIDUS_FINDER_BUDGET_S
ALPHAMELTS_GATE_PATH_WATCHDOG_S = 10 * ALPHAMELTS_GATE_PATH_CPU_BUDGET_S
_UNSET = object()
ALPHAMELTS_REAP_GRACE_S = 1.0
# ``nm -u`` plus ``strings`` verify that the supported alphamelts2 2.3.1
# artifact has no fork, spawn, exec, system, or setsid surface. Arbitrary
# launchers that detach a descendant are outside this process-group contract.
ALPHAMELTS_DESCENDANT_CONTAINMENT = 'process_group'
PETTHERMOTOOLS_WARM_CALL_TIMEOUT_S = 3.0
MELTS_OXIDE_BASIS = (
    'SiO2', 'TiO2', 'Al2O3', 'FeO', 'Fe2O3', 'MgO', 'CaO',
    'Na2O', 'K2O', 'Cr2O3', 'MnO', 'P2O5', 'NiO', 'CoO',
)
MELTS_MAJOR_OXIDES = set(MELTS_OXIDE_BASIS)
# MELTS binding spec: admit only compositions with major oxide sum >95.0 wt%.
# Exact 95.0 wt% is rejected so adapter and provider gates share one boundary.
MELTS_MAJOR_OXIDE_MIN_TOTAL_WT_PCT = 95.0
MELTS_OXIDE_ALIASES = {
    oxide.lower(): oxide
    for oxide in MELTS_OXIDE_BASIS
}
MELTS_OXIDE_ALIASES.update({
    'feo_total': 'FeO_total',
    'feototal': 'FeO_total',
    'feo_tot': 'FeO_total',
})
MELTS_OXIDE_ALIASES.update({
    key.lower(): 'FeO_total' for key in _TOTAL_IRON_AS_FEO_KEYS
})
FE_REDOX_BUFFERS = {'QFM', 'NNO', 'IW', 'HM'}
FE_REDOX_BUFFER_ALIASES = {'FMQ': 'QFM'}
FE3_TO_FEOT_FACTOR = 0.8998
_MELT_MODEL_ID = 'MELTS-v1.0'


def _h2_melt_envelope_diagnostics(temperature_C: float) -> dict[str, Any]:
    return melt_extrapolation_diagnostic(
        float(temperature_C) + CELSIUS_TO_KELVIN_OFFSET,
        _MELT_MODEL_ID,
    )

ALPHAMELTS_REASON_TIMEOUT = 'timeout'
ALPHAMELTS_REASON_SUBPROCESS_DIED = 'subprocess_died'
# External signal exit. Not the binary's own fault, and not a cacheable crash.
# A score-cell wall timeout remains reason `timeout` / category `not_converged`;
# a gate CPU overrun returns flagged `not_converged` before this failure map.
# External signal exits here remain `engine_crash`.
ALPHAMELTS_REASON_EXIT_SIGNAL = 'exit_signal'
ALPHAMELTS_REASON_NONZERO_EXIT = 'nonzero_exit'
ALPHAMELTS_REASON_NO_CONVERGENCE = 'no_convergence'
ALPHAMELTS_REASON_PARSE_EMPTY_OUTPUT = 'parse_empty_output'
ALPHAMELTS_REASON_MISSING_BINARY = 'missing_binary'
ALPHAMELTS_REASON_RUN_MODE_REQUIRED = 'subprocess_run_mode_required'
ALPHAMELTS_REASON_RUN_MODE_INVALID = 'subprocess_run_mode_invalid'
ALPHAMELTS_REASON_MODEL_UNVERIFIED = 'subprocess_model_unverified'
ALPHAMELTS_REASON_CALC_MODE_MISMATCH = 'subprocess_calc_mode_mismatch'
ALPHAMELTS_REASON_EXECUTED_T_MISSING = 'executed_temperature_missing'
ALPHAMELTS_REASON_EXECUTED_T_MISMATCH = 'executed_temperature_mismatch'
ALPHAMELTS_REASON_PRESSURE_UNSUPPORTED = 'subprocess_pressure_below_minimum'
ALPHAMELTS_REASON_TEMPERATURE_UNSUPPORTED = (
    'subprocess_temperature_below_minimum'
)
ALPHAMELTS_REASON_FE_FREE_ABSOLUTE_FO2_CRASH = (
    'subprocess_fe_free_absolute_fo2_crash'
)
# Retired name: the matching scope is still the two-component
# Na2O/K2O-SiO2 family, but that is not the crash predicate.
ALPHAMELTS_REASON_ALKALI_SILICA_BINARY_UNSUPPORTED = (
    ALPHAMELTS_REASON_FE_FREE_ABSOLUTE_FO2_CRASH
)
# t-1469. Two-component CaO-SiO2 SIGABRTs with and without imposed fO2.
# Not the alkali absolute-fO2 family, and not cured by omitting fO2.
ALPHAMELTS_REASON_CAO_SIO2_BINARY_CRASH = (
    'subprocess_cao_sio2_binary_crash'
)
# t-1469. These three Fe-free silicate sets SIGSEGV when the fO2
# resolver imposes a path, absolute or buffered, and compute when it
# does not. Not every Fe-free melt, and not the alkali or CaO-SiO2
# families above.
ALPHAMELTS_REASON_FE_FREE_SILICATE_IMPOSED_FO2_CRASH = (
    'subprocess_fe_free_silicate_imposed_fo2_crash'
)
_CAO_SIO2_BINARY = frozenset({'CaO', 'SiO2'})
_FE_FREE_SILICATE_IMPOSED_FO2_CRASH_FAMILIES = (
    frozenset({'Al2O3', 'CaO', 'SiO2'}),
    frozenset({'Al2O3', 'SiO2'}),
    frozenset({'CaO', 'Na2O', 'SiO2'}),
)
ALPHAMELTS_REASON_FO2_CONSTRAINT_INVALID = 'fo2_constraint_invalid'
ALPHAMELTS_REASON_FO2_CONSTRAINT_UNAPPLIED = 'fo2_constraint_unapplied'
ALPHAMELTS_REASON_SYSTEM_OUTPUT_MISSING = 'system_output_missing'
ALPHAMELTS_REASON_PHASE_MASS_INCOMPLETE = 'phase_mass_incomplete'
ALPHAMELTS_REASON_VAPOR_PROJECTION_EMPTY = 'vapor_projection_empty'
# MELTS-file temperature *string* precision. Empirically (b-102 probe,
# alphamelts2 2.3.1, 2026-07-27): the binary accepts full-precision
# "Initial Temperature: 952.377371" and executes at binary32(T).
# The previous :.1f channel quantized the request to 0.1 C and made the
# isothermal guard unable to distinguish engine disobedience from our own
# serialization (owner repro: 952.377371 → written 952.4 → executed
# 952.400024 → typed executed_temperature_mismatch refusal).
#
# Determinant (b-102 closure-2 / milestone quality-cx P1): the engine's
# IEEE-754 binary32 representation is the true contract identity — not the
# six-decimal string alone. Distinct six-decimal inputs that collapse to one
# binary32 bucket (952.377371 / 952.377372 / 952.377380 → 952.3773803710938)
# execute as one setpoint and MUST share one contract T, one cache key, and
# one melts-file string. ``serialize_melts_file_temperature_C`` quantizes to
# binary32 first; the :.6f rendering of that binary32 value is the melts-file
# / MINT/MAXT string and round-trips to the same binary32 when the engine
# parses (asserted in tests).
ALPHAMELTS_MELTS_FILE_TEMPERATURE_DECIMALS = 6
# Isothermal guard residual: executed vs binary32-contract T.
# IEEE-754 binary32 unit in the last place:
#   ulp(T) = 2^(floor(log2(|T|)) - 23)
# Furnace domain is |T| < 2^12 = 4096 C, so the coarsest ulp is
#   ulp_max = 2^(11 - 23) = 2^-12 = 2.44140625e-4 C.
# Bound = 2 * ulp_max = 4.8828125e-4 C.
# Premise: after binary32 quantization the contract is the engine storage
# form, so a matching execution residual is 0; the bound is for parser /
# print-path noise around that identity, not a per-bucket identity test.
# Algebra: near 952 C, exponent floor(log2(952)) = 9, so
#   ulp(952 C) = 2^(9-23) = 2^-14 = 6.103515625e-5 C.
# Unit check: abs_tol is in C; executed and contract T are in C.
# Sanity: contract 952.3773803710938 and the next binary32 value
# 952.37744140625 differ by one ulp (6.103515625e-5 C) and still pass
# math.isclose under 2*ulp_max. A 0.5 C mismatch still fails by ~1000x.
# The predicate therefore refuses large setpoint disobedience, not every
# distinct binary32 bucket.
ALPHAMELTS_EXECUTED_T_TOLERANCE_C = 2.0 * (2.0 ** (11 - 23))
# System_main_tbl.txt prints Temperature to 2 decimal places (observed:
# executed 952.377380 → table cell "952.38"). The abs_tol below is the
# full 0.01 C print quantum, not the 0.005 C half-quantum nearest-rounding
# bound. math.isclose(..., abs_tol=0.01) can accept a table cell that is
# not the two-decimal rendering of stdout (952.371 vs 952.38: rounding
# of 952.371 is 952.37; delta 0.009 C still passes).
ALPHAMELTS_SYSTEM_TABLE_T_TOLERANCE_C = 0.01
# System_main_tbl.txt prints fO2(absolute) to 3 decimal places. Nearest-value
# rounding therefore loses up to 0.5e-3 log10 units; the extra 1e-7 clears the
# decimal-to-binary boundary while remaining below one emitted 1e-3 quantum.
ALPHAMELTS_FO2_ECHO_TOLERANCE_LOG10 = 5.001e-4
ALPHAMELTS_PHASE_MASS_DISPLAY_RESOLUTION_G = 0.001
# Same object as MELTS_CARRIED_COMPONENT_MIN_WT_PCT. The .melts serializer
# and the Fe-free couple test share this floor: iron the file drops cannot
# be the buffer an imposed fO2 would require.
ALPHAMELTS_MIN_EMITTED_COMPONENT_WT_PCT = MELTS_CARRIED_COMPONENT_MIN_WT_PCT


def _format_melts_file_fO2_offset(fO2_offset: float) -> str:
    return f'{float(fO2_offset):.12g}'


def serialize_melts_file_temperature_C(temperature_C: float) -> float:
    """Quantize request T to the AlphaMELTS binary32 determinant.

    AlphaMELTS stores and executes temperature as IEEE-754 binary32. That
    representation is the isothermal contract identity: melts-file string,
    ``ALPHAMELTS_MINT``/``MAXT``, isothermal guard, and every cache key for
    this channel must all derive from it. Distinct six-decimal inputs that
    land in one binary32 bucket therefore share one contract T / key / string.

    Returns the binary32 value as a Python float (``struct`` pack/unpack of
    ``'f'``). Callers emit the melts-file / env string with
    ``f'{contract:.{ALPHAMELTS_MELTS_FILE_TEMPERATURE_DECIMALS}f}'``; that
    rendering round-trips to the same binary32 when the engine parses.
    Double-serializing is idempotent (``binary32(binary32(T)) == binary32(T)``).
    """
    value = float(temperature_C)
    return struct.unpack('f', struct.pack('f', value))[0]

ALPHAMELTS_BACKEND_FAILURE_REASON_CODE_KEY = 'backend_failure_reason_code'
ALPHAMELTS_BACKEND_FAILURE_CATEGORY_KEY = 'backend_failure_category'
ALPHAMELTS_BACKEND_FAILURE_CATEGORY_BY_REASON = {
    ALPHAMELTS_REASON_TIMEOUT: OutOfDomainReason.NOT_CONVERGED.value,
    ALPHAMELTS_REASON_SUBPROCESS_DIED: 'engine_crash',
    ALPHAMELTS_REASON_EXIT_SIGNAL: 'engine_crash',
    ALPHAMELTS_REASON_NONZERO_EXIT: OutOfDomainReason.NOT_CONVERGED.value,
    ALPHAMELTS_REASON_NO_CONVERGENCE: 'out_of_domain',
    ALPHAMELTS_REASON_PARSE_EMPTY_OUTPUT: OutOfDomainReason.NOT_CONVERGED.value,
    ALPHAMELTS_REASON_MISSING_BINARY: OutOfDomainReason.BACKEND_UNAVAILABLE.value,
    ALPHAMELTS_REASON_RUN_MODE_REQUIRED: 'contract_error',
    ALPHAMELTS_REASON_RUN_MODE_INVALID: 'contract_error',
    ALPHAMELTS_REASON_MODEL_UNVERIFIED: 'contract_error',
    ALPHAMELTS_REASON_CALC_MODE_MISMATCH: 'contract_error',
    ALPHAMELTS_REASON_EXECUTED_T_MISSING: 'parse_error',
    ALPHAMELTS_REASON_EXECUTED_T_MISMATCH: 'contract_error',
    ALPHAMELTS_REASON_PRESSURE_UNSUPPORTED: 'out_of_domain',
    ALPHAMELTS_REASON_TEMPERATURE_UNSUPPORTED: 'out_of_domain',
    ALPHAMELTS_REASON_FE_FREE_ABSOLUTE_FO2_CRASH: 'engine_crash',
    ALPHAMELTS_REASON_CAO_SIO2_BINARY_CRASH: 'engine_crash',
    ALPHAMELTS_REASON_FE_FREE_SILICATE_IMPOSED_FO2_CRASH: 'engine_crash',
    ALPHAMELTS_REASON_FO2_CONSTRAINT_INVALID: 'contract_error',
    ALPHAMELTS_REASON_FO2_CONSTRAINT_UNAPPLIED: 'contract_error',
    ALPHAMELTS_REASON_SYSTEM_OUTPUT_MISSING: 'parse_error',
    ALPHAMELTS_REASON_PHASE_MASS_INCOMPLETE: 'parse_error',
    ALPHAMELTS_REASON_VAPOR_PROJECTION_EMPTY: 'contract_error',
}

ALPHAMELTS_BACKEND_FAILURE_MESSAGES = {
    ALPHAMELTS_REASON_TIMEOUT: 'AlphaMELTS subprocess timed out',
    ALPHAMELTS_REASON_SUBPROCESS_DIED: (
        'AlphaMELTS subprocess exited before producing a result'
    ),
    ALPHAMELTS_REASON_EXIT_SIGNAL: (
        'AlphaMELTS subprocess was killed by an external signal'
    ),
    ALPHAMELTS_REASON_NONZERO_EXIT: (
        'AlphaMELTS subprocess returned a nonzero exit code'
    ),
    ALPHAMELTS_REASON_NO_CONVERGENCE: (
        'AlphaMELTS reported no convergence before phase rows'
    ),
    ALPHAMELTS_REASON_PARSE_EMPTY_OUTPUT: (
        'AlphaMELTS stdout had no parseable phase assemblage'
    ),
    ALPHAMELTS_REASON_MISSING_BINARY: (
        'AlphaMELTS subprocess binary was not available'
    ),
    ALPHAMELTS_REASON_RUN_MODE_REQUIRED: (
        'AlphaMELTS subprocess run mode was not selected explicitly'
    ),
    ALPHAMELTS_REASON_RUN_MODE_INVALID: (
        'AlphaMELTS subprocess run mode was invalid'
    ),
    ALPHAMELTS_REASON_MODEL_UNVERIFIED: (
        'AlphaMELTS subprocess model has no verified calc-mode mapping'
    ),
    ALPHAMELTS_REASON_CALC_MODE_MISMATCH: (
        'Ambient ALPHAMELTS_CALC_MODE conflicts with the resolved model'
    ),
    ALPHAMELTS_REASON_EXECUTED_T_MISSING: (
        'AlphaMELTS did not report its executed temperature'
    ),
    ALPHAMELTS_REASON_EXECUTED_T_MISMATCH: (
        'AlphaMELTS executed at a temperature other than the isothermal request'
    ),
    ALPHAMELTS_REASON_PRESSURE_UNSUPPORTED: (
        'AlphaMELTS subprocess does not support the requested pressure'
    ),
    ALPHAMELTS_REASON_TEMPERATURE_UNSUPPORTED: (
        'AlphaMELTS subprocess does not support the requested temperature'
    ),
    ALPHAMELTS_REASON_FE_FREE_ABSOLUTE_FO2_CRASH: (
        'AlphaMELTS subprocess crash family: Fe-free melt with an imposed '
        'absolute fO2. Matching scope is the two-component Na2O/K2O-SiO2 '
        'family that hits that trigger; the predicate is not no-Fe. A '
        'separate Fe-bearing sub-34 wt% SiO2 crash family is gated in '
        'engines/alphamelts/domain.py'
    ),
    ALPHAMELTS_REASON_CAO_SIO2_BINARY_CRASH: (
        'AlphaMELTS subprocess crash family: two-component CaO-SiO2. '
        'The binary SIGABRTs on this composition with an imposed fO2 '
        'path and with no fO2 path. Measured with Absolute, with FMQ, '
        'and with the path omitted. This is not the Na2O/K2O-SiO2 '
        'absolute-fO2 family.'
    ),
    ALPHAMELTS_REASON_FE_FREE_SILICATE_IMPOSED_FO2_CRASH: (
        'AlphaMELTS subprocess crash family: Fe-free silicate with an '
        'imposed fO2 path, absolute or buffered. Matching scope is the '
        'measured Al2O3-CaO-SiO2, Al2O3-SiO2, and CaO-Na2O-SiO2 sets. '
        'Absolute, FMQ, NNO, IW, and HM SIGSEGV; the same melts compute '
        'when the resolver writes no path. The two-component '
        'Na2O/K2O-SiO2 family keeps '
        'subprocess_fe_free_absolute_fo2_crash. The two-component '
        'CaO-SiO2 family is subprocess_cao_sio2_binary_crash and dies '
        'with no imposed path as well.'
    ),
    ALPHAMELTS_REASON_FO2_CONSTRAINT_INVALID: (
        'AlphaMELTS subprocess fO2 constraint was invalid'
    ),
    ALPHAMELTS_REASON_FO2_CONSTRAINT_UNAPPLIED: (
        'AlphaMELTS transport cannot apply the requested absolute fO2'
    ),
    ALPHAMELTS_REASON_SYSTEM_OUTPUT_MISSING: (
        'AlphaMELTS did not emit required system properties'
    ),
    ALPHAMELTS_REASON_PHASE_MASS_INCOMPLETE: (
        'AlphaMELTS phase rows do not close to the engine system mass'
    ),
    ALPHAMELTS_REASON_VAPOR_PROJECTION_EMPTY: (
        'Positive-liquid AlphaMELTS state lacks a sourced vapor-pressure map'
    ),
}


class AlphaMELTSSubprocessContractError(MeltBackendError):
    """Typed failure raised by ``_alphamelts_backend_failure_error``.

    ``_parse_liquidus_C`` and ``_parse_executed_temperatures_C`` wrap
    unparseable or non-finite regex tokens with this type. Other parsers
    in this module are not covered by that wrap.
    """


class AlphaMELTSConfigurationError(ValueError):
    """Typed failure for invalid AlphaMELTS backend configuration."""


def _validated_timeout_s(value: object) -> float:
    try:
        if not is_declared_real_scalar(value, allow_numeric_str=True):
            raise TypeError
        timeout_s = float(value)
    except (TypeError, ValueError) as exc:
        raise AlphaMELTSConfigurationError(
            'AlphaMELTS timeout_s must be finite and positive'
        ) from exc
    if not math.isfinite(timeout_s) or timeout_s <= 0.0:
        raise AlphaMELTSConfigurationError(
            'AlphaMELTS timeout_s must be finite and positive'
        )
    return timeout_s


def _kill_alphamelts_process_group(
    process: subprocess.Popen,
) -> bool:
    group_killed = False
    if os.name == 'posix':
        try:
            os.killpg(process.pid, signal.SIGKILL)
            group_killed = True
        except ProcessLookupError:
            pass
        except OSError:
            logger.warning(
                'AlphaMELTS process-group kill failed during timeout cleanup',
                exc_info=True,
            )
    try:
        launcher_running = process.poll() is None
    except Exception:
        logger.warning(
            'AlphaMELTS launcher poll failed during timeout cleanup',
            exc_info=True,
        )
        launcher_running = True
    if launcher_running:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        except Exception:
            logger.warning(
                'AlphaMELTS launcher kill failed during timeout cleanup',
                exc_info=True,
            )
    return group_killed


def _close_subprocess_pipes(process: subprocess.Popen) -> None:
    for stream_name in ('stdin', 'stdout', 'stderr'):
        stream = getattr(process, stream_name, None)
        if stream is not None and not stream.closed:
            stream.close()


def _cleanup_alphamelts_subprocess(
    process: subprocess.Popen,
    *,
    deadline: float,
    group_killed: bool,
) -> bool:
    try:
        if process.poll() is None:
            group_killed = (
                _kill_alphamelts_process_group(process) or group_killed
            )
    except Exception:
        logger.warning(
            'AlphaMELTS kill cleanup failed after subprocess execution',
            exc_info=True,
        )
    remaining_s = max(0.0, deadline - time.monotonic())
    try:
        process.wait(timeout=remaining_s * 0.5)
    except subprocess.TimeoutExpired:
        try:
            group_killed = (
                _kill_alphamelts_process_group(process) or group_killed
            )
        except Exception:
            logger.warning(
                'AlphaMELTS retry kill failed during timeout cleanup',
                exc_info=True,
            )
        try:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            logger.warning(
                'AlphaMELTS launcher was not reaped before cleanup deadline'
            )
        except Exception:
            logger.warning(
                'AlphaMELTS final launcher reap failed during timeout cleanup',
                exc_info=True,
            )
    except Exception:
        logger.warning(
            'AlphaMELTS launcher reap failed during timeout cleanup',
            exc_info=True,
        )
    try:
        _close_subprocess_pipes(process)
    except Exception:
        logger.warning(
            'AlphaMELTS pipe close failed during timeout cleanup',
            exc_info=True,
        )
    return group_killed


def _run_alphamelts_subprocess(
    args: list[str],
    *,
    cwd: str | None = None,
    input: str | None = None,
    capture_output: bool = True,
    text: bool = True,
    timeout: float,
    env: Mapping[str, str] | None = None,
    interact=None,
) -> subprocess.CompletedProcess:
    if not capture_output:
        raise ValueError('AlphaMELTS subprocess requires captured output')
    deadline = time.monotonic() + timeout
    reap_reserve_s = min(ALPHAMELTS_REAP_GRACE_S, timeout * 0.25)
    execution_timeout_s = max(timeout - reap_reserve_s, timeout * 0.5)
    process = subprocess.Popen(
        args,
        cwd=cwd,
        stdin=subprocess.PIPE if input is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=text,
        env=env,
        start_new_session=True,
    )
    group_killed = False
    timeout_error: subprocess.TimeoutExpired | None = None
    try:
        try:
            if interact is None:
                stdout, stderr = process.communicate(
                    input=input,
                    timeout=execution_timeout_s,
                )
            else:
                stdout, stderr = interact(process, time.monotonic() + execution_timeout_s)
        except subprocess.TimeoutExpired as exc:
            try:
                group_killed = _kill_alphamelts_process_group(process)
            except Exception:
                logger.warning(
                    'AlphaMELTS initial kill failed during timeout cleanup',
                    exc_info=True,
                )
            remaining_s = max(0.0, deadline - time.monotonic())
            try:
                stdout, stderr = process.communicate(
                    timeout=remaining_s * 0.5,
                )
            except subprocess.TimeoutExpired:
                stdout, stderr = exc.output, exc.stderr
            except Exception:
                logger.warning(
                    'AlphaMELTS communicate failed during timeout cleanup',
                    exc_info=True,
                )
                stdout, stderr = exc.output, exc.stderr
            timeout_error = subprocess.TimeoutExpired(
                args,
                timeout,
                output=stdout,
                stderr=stderr,
            )
            timeout_error.pid = process.pid  # type: ignore[attr-defined]
            raise timeout_error from exc
        return subprocess.CompletedProcess(
            args=args,
            returncode=process.returncode,
            stdout=stdout,
            stderr=stderr,
        )
    finally:
        try:
            group_killed = _cleanup_alphamelts_subprocess(
                process,
                deadline=deadline,
                group_killed=group_killed,
            )
        except Exception:
            logger.warning(
                'AlphaMELTS subprocess cleanup failed',
                exc_info=True,
            )
        if timeout_error is not None:
            timeout_error.process_group_killed = (  # type: ignore[attr-defined]
                group_killed
            )
            try:
                launcher_reaped = process.poll() is not None
            except Exception:
                logger.warning(
                    'AlphaMELTS launcher status failed after timeout cleanup',
                    exc_info=True,
                )
                launcher_reaped = False
            timeout_error.launcher_reaped = launcher_reaped  # type: ignore[attr-defined]
            timeout_error.descendant_containment = (  # type: ignore[attr-defined]
                ALPHAMELTS_DESCENDANT_CONTAINMENT
            )


def _alphamelts_backend_failure_category(reason_code: str,
                                         backend_status: str | None = None
                                         ) -> str | None:
    return (
        ALPHAMELTS_BACKEND_FAILURE_CATEGORY_BY_REASON.get(reason_code)
        or backend_status
    )


def _annotate_alphamelts_backend_failure(
    payload: dict[str, object],
    *,
    reason_code: str | None,
    backend_status: str | None = None,
    message: str | None = None,
) -> dict[str, object]:
    if reason_code is None:
        return payload
    payload[ALPHAMELTS_BACKEND_FAILURE_REASON_CODE_KEY] = str(reason_code)
    category = _alphamelts_backend_failure_category(
        str(reason_code),
        backend_status,
    )
    if category is not None:
        payload[ALPHAMELTS_BACKEND_FAILURE_CATEGORY_KEY] = category
    if message is not None:
        payload.setdefault('backend_status_reason_message', message)
    return payload


def _signal_name(returncode: int) -> str:
    try:
        return signal.Signals(-int(returncode)).name
    except ValueError:
        return f'signal {-int(returncode)}'


def _require_live_gate_worker(
    process, *, started_at=None, cpu_usage_before=None,
) -> int | None:
    """Stop before parsing output from a worker that exited by signal."""
    returncode = process.poll()
    if returncode is None or returncode >= 0:
        return returncode
    signal_name = _signal_name(returncode)
    if signal_is_binary_fault(signal_name):
        raise ValueError(
            f'AlphaMELTS worker exited after native {signal_name}'
        )
    call_cpu = (
        reaped_child_cpu_seconds_since(cpu_usage_before)
        if cpu_usage_before is not None
        else None
    )
    call_wall = (
        max(0.0, time.monotonic() - started_at)
        if started_at is not None
        else None
    )
    # A signal exit is a worker failure, not proof that the wall watchdog
    # expired. Only an actual deadline expiry is retried on a fresh worker.
    raise _GateEngineEnvironmentRefusal(
        'alphamelts',
        attempt_count=1,
        cpu_seconds_consumed=None,
        reason='gate_engine_worker_exited',
        last_call_wall_seconds=call_wall,
        last_call_cpu_seconds=call_cpu,
    )


def _gate_worker_cpu_sample(process, *, started_at, cpu_usage_before):
    """Sample a live worker, or use its reaped CPU after a normal exit."""
    sample = process_cpu_seconds(process.pid)
    if sample is not None:
        return sample, False
    returncode = _require_live_gate_worker(
        process,
        started_at=started_at,
        cpu_usage_before=cpu_usage_before,
    )
    if returncode is None:
        raise _GateEngineCpuMeasurementUnavailable('alphamelts')
    # poll() has reaped a normally exited worker. psutil can no longer read
    # its PID, so use the child CPU delta after wait; a missing reaped sample
    # is not a failure of a live process and must not become physics input.
    return reaped_child_cpu_seconds_since(cpu_usage_before), True


def _gate_cpu_seconds_since(current_cpu, cpu_start):
    if current_cpu is None:
        return None
    if cpu_start is None:
        return current_cpu
    return max(0.0, current_cpu - cpu_start)


def _gate_phase_block_for_system_row(blocks, row_id: str) -> str:
    """Resolve a completed phase block without indexing partial output."""
    phase_block = blocks.get(str(row_id))
    if phase_block is None:
        raise ValueError(
            f'cooling path phase block missing for system row {row_id}'
        )
    return phase_block


def _crash_stderr_tail(stderr: str | None) -> str:
    """Last 4000 characters of a signal-death stderr.

    The isolated-worker crash cell calls this helper. A second slice
    would split the bound.
    """
    if not stderr:
        return ''
    return stderr[-4000:]


def _regolith_diagnostics_root() -> Path:
    """Temp directory that already holds the engine diagnostic logs."""
    return Path(tempfile.gettempdir(), 'regolith-pyrolysis-simulator')


_ALPHAMELTS_CRASH_INPUT_DIR_NAME = 'alphamelts-crash-inputs'
_ALPHAMELTS_CRASH_INPUT_MAX_FILES = 256
_ALPHAMELTS_CRASH_INPUT_LOCK_NAME = '.retention.lock'


def _retain_crash_melts_input(melts_path: Path) -> tuple[str, str]:
    """Copy the .melts input into the crash-input directory.

    The file name is the sha256, so a repeated crash of the same input
    keeps one copy. Raises on failure; the caller leaves the refusal
    unchanged.
    """
    payload = Path(melts_path).read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    directory = _regolith_diagnostics_root() / _ALPHAMELTS_CRASH_INPUT_DIR_NAME
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f'{digest}.melts'
    lock_path = directory / _ALPHAMELTS_CRASH_INPUT_LOCK_NAME
    with lock_path.open('a+b') as lock_file:
        # Closing the file releases the kernel lock even if publish/prune fails.
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        if not destination.is_file() or destination.read_bytes() != payload:
            temporary = directory / f'.{digest}.{os.getpid()}.tmp'
            try:
                temporary.write_bytes(payload)
                os.replace(temporary, destination)
            finally:
                temporary.unlink(missing_ok=True)
        _prune_crash_melt_inputs(directory, destination)
    return digest, str(destination)


def _prune_crash_melt_inputs(directory: Path, protected: Path) -> None:
    """Delete the oldest retained inputs past the cap.

    ``protected`` is the file just published and is never removed.
    OSError is swallowed: pruning must not change the refusal.
    """
    try:
        cap = int(_ALPHAMELTS_CRASH_INPUT_MAX_FILES)
        entries = [
            path for path in directory.glob('*.melts') if path.is_file()
        ]
        overflow = len(entries) - cap
        if overflow <= 0:
            return
        protected_resolved = protected.resolve()
        ordered = sorted(
            entries,
            key=lambda path: (path.stat().st_mtime_ns, path.name),
        )
        removed = 0
        for path in ordered:
            if removed >= overflow:
                return
            if path.resolve() == protected_resolved:
                continue
            path.unlink()
            removed += 1
    except OSError:
        return


def _subprocess_died_diagnostics(
    melts_path: Path,
    stderr: str | None,
) -> dict[str, object]:
    """Bounded stderr tail and retained .melts identity. Never raises."""
    extra: dict[str, object] = {}
    try:
        tail = _crash_stderr_tail(
            stderr if isinstance(stderr, str) else ''
        )
    except Exception:
        logger.warning(
            'AlphaMELTS crash stderr tail failed',
            exc_info=True,
        )
        tail = ''
    if tail:
        extra['stderr_tail'] = tail
    try:
        digest, retained = _retain_crash_melts_input(melts_path)
    except Exception:
        logger.warning(
            'AlphaMELTS crash input retention failed',
            exc_info=True,
        )
        return extra
    extra['melts_sha256'] = digest
    extra['melts_path'] = retained
    return extra


def _alphamelts_backend_failure_detail(reason_code: str,
                                       detail: str | None = None) -> str:
    message = ALPHAMELTS_BACKEND_FAILURE_MESSAGES[reason_code]
    if detail:
        return (
            f'{message} [backend_status_reason={reason_code}]: {detail}'
        )
    return f'{message} [backend_status_reason={reason_code}]'


def _alphamelts_backend_failure_error(reason_code: str,
                                      detail: str | None = None
                                      ) -> AlphaMELTSSubprocessContractError:
    error = AlphaMELTSSubprocessContractError(
        _alphamelts_backend_failure_detail(reason_code, detail)
    )
    error.backend_status_reason = reason_code  # type: ignore[attr-defined]
    error.backend_failure_reason_code = reason_code  # type: ignore[attr-defined]
    error.backend_failure_category = _alphamelts_backend_failure_category(
        reason_code
    )  # type: ignore[attr-defined]
    error.backend_status_reason_message = (
        ALPHAMELTS_BACKEND_FAILURE_MESSAGES[reason_code]
    )
    return error


def _float_engine_numeric_token(token: str, *, context: str) -> float:
    """Parse one engine stdout token captured by a numeric regex.

    The liquidus and executed-T regexes admit any string of ``[0-9.+-Ee]``,
    including tokens that are not IEEE floats (``...``) and tokens that
    overflow to inf (``1e999``). A bare ``float()`` on those paths leaked
    ``ValueError`` or returned a non-finite value. Scope: this helper, used
    by ``_parse_liquidus_C`` and ``_parse_executed_temperatures_C``.
    """
    try:
        value = float(token)
    except ValueError as exc:
        raise _alphamelts_backend_failure_error(
            ALPHAMELTS_REASON_SYSTEM_OUTPUT_MISSING,
            f'unparseable engine numeric token {token!r} ({context})',
        ) from exc
    if not math.isfinite(value):
        raise _alphamelts_backend_failure_error(
            ALPHAMELTS_REASON_SYSTEM_OUTPUT_MISSING,
            f'non-finite engine numeric token {token!r} ({context})',
        )
    return value


def _normalize_subprocess_run_mode(
    value: AlphaMELTSSubprocessRunMode | str | None,
) -> AlphaMELTSSubprocessRunMode:
    if value is None:
        raise _alphamelts_backend_failure_error(
            ALPHAMELTS_REASON_RUN_MODE_REQUIRED
        )
    if isinstance(value, AlphaMELTSSubprocessRunMode):
        return value
    try:
        return AlphaMELTSSubprocessRunMode(str(value))
    except ValueError as exc:
        raise _alphamelts_backend_failure_error(
            ALPHAMELTS_REASON_RUN_MODE_INVALID,
            repr(value),
        ) from exc


def _run_petthermotools_worker(
    connection,
    operation: str,
    model_code: int,
    args: tuple,
    kwargs: dict,
) -> None:
    """Run one PetThermoTools native call in a killable child process."""
    try:
        try:
            module = importlib.import_module('petthermotools')
        except ImportError:
            module = _petthermotools_external_call(
                lambda: importlib.import_module('PetThermoTools')
            )
        except Exception as exc:
            raise _PetThermoToolsExternalCallFailure(
                type(exc).__name__, str(exc)
            ) from exc
        call_kwargs = dict(kwargs)
        if operation in {'equilibrate_MELTS', 'findLiq_MELTS'}:
            loader = _petthermotools_external_call(
                lambda: getattr(module, 'MELTSdynamic', None)
            )
            if loader is None:
                meltsdynamic = _petthermotools_external_call(
                    lambda: importlib.import_module('meltsdynamic')
                )
                loader = _petthermotools_external_call(
                    lambda: getattr(meltsdynamic, 'MELTSdynamic', None)
                )
            if loader is None:
                raise _PetThermoToolsUnavailable(
                    'MELTSdynamic loader not found'
                )
            call_kwargs['melts'] = _petthermotools_external_call(
                lambda: loader(model_code)
            )
        function = _petthermotools_external_call(
            lambda: getattr(module, operation)
        )
        result = _petthermotools_external_call(
            lambda: function(*args, **call_kwargs)
        )
        connection.send(('ok', result))
    except BaseException as exc:  # pragma: no cover - child/native boundary
        connection.send((
            'error', type(exc).__name__, str(exc), traceback.format_exc(),
        ))
    finally:
        connection.close()


def _bootstrap_petthermotools_worker(model_code: int):
    """Import PetThermoTools and retain the ``MELTSdynamic`` loader.

    This bootstrap does not construct a payload. ``_handle_petthermotools_request``
    constructs one ``MELTSdynamic`` per ``equilibrate_MELTS`` / ``findLiq_MELTS``
    call.
    """
    try:
        module = _petthermotools_external_call(
            lambda: importlib.import_module('petthermotools')
        )
    except _PetThermoToolsExternalCallFailure as exc:
        if not isinstance(exc.__cause__, ImportError):
            raise
        module = _petthermotools_external_call(
            lambda: importlib.import_module('PetThermoTools')
        )
    loader = _petthermotools_external_call(
        lambda: getattr(module, 'MELTSdynamic', None)
    )
    if loader is None:
        meltsdynamic = _petthermotools_external_call(
            lambda: importlib.import_module('meltsdynamic')
        )
        loader = _petthermotools_external_call(
            lambda: getattr(meltsdynamic, 'MELTSdynamic', None)
        )
    if loader is None:
        raise ImportError('MELTSdynamic loader not found')
    resource = {
        'module': module,
        'loader': loader,
        'model_code': int(model_code),
    }
    version = _petthermotools_external_call(
        lambda: getattr(module, '__version__', None)
    )
    return resource, str(version or 'available')


def _handle_petthermotools_request(resource, request, _errlog):
    """Run one PetThermoTools operation from a warm-worker resource.

    For ``equilibrate_MELTS`` and ``findLiq_MELTS``, construct a new
    ``MELTSdynamic`` via ``resource['loader']`` for this call. Other
    operations pass through without that construction. This function does
    not compare reused-versus-fresh payloads, so payload mutation is not an
    established cause of request-order dependence here.
    """
    operation = str(request['operation'])
    call_kwargs = dict(request.get('kwargs') or {})
    if operation in {'equilibrate_MELTS', 'findLiq_MELTS'}:
        # Keep imports resident; construct a fresh MELTSdynamic for this
        # operation. This module has no reused-versus-fresh A/B of
        # PetThermoTools output, so reconstruction is the implemented
        # isolation, not a measured counterfactual.
        loader = resource['loader']
        model_code = resource['model_code']
        call_kwargs['melts'] = _petthermotools_external_call(
            lambda: loader(model_code)
        )
    module = resource['module']
    function = _petthermotools_external_call(
        lambda: getattr(module, operation)
    )
    args = tuple(request.get('args') or ())
    return _petthermotools_external_call(
        lambda: function(*args, **call_kwargs)
    )


def _petthermotools_external_call(call):
    try:
        return call()
    except Exception as exc:
        raise _PetThermoToolsExternalCallFailure(
            type(exc).__name__, str(exc)
        ) from exc


def _decode_petthermotools_remote_failure(
    exception_name: str,
    detail: str,
) -> _PetThermoToolsExternalCallFailure | None:
    if exception_name != _PetThermoToolsExternalCallFailure.__name__:
        return None
    exception_class, _, message = detail.partition(': ')
    return _PetThermoToolsExternalCallFailure(
        exception_class or 'Exception',
        message or detail,
    )


_PETTHERMOTOOLS_OPTIONAL_IMPORT_NAMES = frozenset({
    'ImportError',
    'ModuleNotFoundError',
})


def _reraise_petthermotools_startup_failure(
    exc: EngineWorkerRemoteError,
) -> None:
    """Apply the shared remote decoder to the first worker start."""

    external_failure = _decode_petthermotools_remote_failure(
        exc.exc_name,
        exc.detail,
    )
    origin_name = (
        external_failure.exception_class
        if external_failure is not None
        else exc.exc_name
    )
    if origin_name in _PETTHERMOTOOLS_OPTIONAL_IMPORT_NAMES:
        raise ImportError(
            'PetThermoTools worker initialization failed: '
            f'{exc.detail}\n{exc.remote_traceback}'
        ) from exc
    if external_failure is not None:
        raise external_failure from exc
    raise exc


PETTHERMOTOOLS_NON_PHASE_KEYS = {
    'All', 'Mass', 'Volume', 'rho', 'Conditions', 'Input', 'Affinity',
    'Activities', 'activities', 'activity_coefficients',
    'melt_oxide_activities',
    'chemical_potentials', 'chem_potentials', 'mu', 'mu_oxides',
    'oxide_mu', 'standard_chemical_potentials', 'pure_chemical_potentials',
    'reference_chemical_potentials', 'mu0', 'mu0_oxides', 'oxide_mu0',
}
# Single-sourced from the physical_constants leaf (SC-CONST pass-B); byte-identical
# to the prior local literal (8.31446261815324).
GAS_CONSTANT_J_PER_MOL_K = GAS_CONSTANT
ACTIVITY_KEYS_BY_VAPOR_SPECIES = {
    'Na': ('Na', 'Na2O'),
    'K': ('K', 'K2O'),
    'Mg': ('Mg', 'MgO'),
    'Fe': ('Fe', 'FeO'),
    'Ca': ('Ca', 'CaO'),
    'Al': ('Al', 'Al2O3'),
    'Si': ('Si', 'SiO2'),
    'SiO': ('SiO', 'SiO2'),
    'Ti': ('Ti', 'TiO2'),
    'Cr': ('Cr', 'Cr2O3'),
    'CrO2': ('CrO2', 'Cr2O3'),
    'Mn': ('Mn', 'MnO'),
}


@dataclass(frozen=True)
class VaporPressureActivityRefusal:
    """Status-bearing refusal when a required vapor-pressure input is missing."""

    missing_precursor_species: tuple[str, ...]
    context: str
    reason: str = 'missing_melt_activity'

    def diagnostic(self) -> dict[str, object]:
        return {
            'status': 'refused',
            'reason': self.reason,
            'missing_precursor_species': list(self.missing_precursor_species),
            'context': self.context,
        }


def activity_from_chem_potential(mu: float, mu0: float, T_K: float) -> float:
    """Convert chemical potential to pure-endmember-referenced activity."""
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
    return math.exp((mu_val - mu0_val) / (GAS_CONSTANT_J_PER_MOL_K * T_val))


class _MELTSBackendSupport(MeltBackend):
    """
    AlphaMELTS thermodynamic backend.

    Shared MELTS-family input, domain, result, and diagnostic plumbing.
    """

    backend_name = 'alphamelts'

    def __init__(self, *, model_name: str = DEFAULT_ALPHAMELTS_MODEL):
        self._mode: Optional[str] = None  # 'python_api' or 'subprocess'
        self._engine_path: Optional[Path] = None
        self._binary_path: Optional[Path] = None
        self._pet_available = False
        self._pet_module = None
        self._pet_melts = None
        self._pet_import_error: tuple[str, str] | None = None
        self._pet_payload_preloaded = False
        self._pet_worker: Optional[WarmEngineWorker] = None
        self._pet_warm_enabled = False
        self._pet_warm_timeout_s = PETTHERMOTOOLS_WARM_CALL_TIMEOUT_S
        self._engine_version: Optional[str] = None
        self._vaporock_available = False
        self._vaporock_helper: Optional[VapoRockBackend] = None
        self._redox_buffer: Optional[str] = None
        self._fo2_offset: Optional[float] = None
        self._fe3fet_ratio: Optional[float] = None
        self._raw_model_name = model_name
        self._model = str(model_name)
        self._model_calc_mode: str | None = None
        self._effective_subprocess_calc_mode: str | None = None
        self._subprocess_calc_mode_conflict = False
        self._subprocess_model_error: str | None = None
        self._subprocess_calc_mode_configured = False
        self._python_api_model: tuple[str, int] | None = None
        self._timeout_s = ALPHAMELTS_DEFAULT_TIMEOUT_S
        self._last_normalization_warnings: List[str] = []
        self._vapor_pressure_table: Optional[dict] = None
        self._subprocess_vapor_pressure_provider = None
        self._vapor_transport_pO2_bar = DEFAULT_VACUUM_FLOOR_BAR
        self._vapor_transport_pO2_admission = 'environment'
        self._configured_vapor_transport_pO2_bar = self._vapor_transport_pO2_bar
        self._vapor_transport_floor_bar = vacuum_floor_bar_for_environment()
        self._configured_vapor_transport_floor_bar = self._vapor_transport_floor_bar
        self._transport_pO2_extrapolation_notice: Optional[str] = None
        self._pseudo_vapor_pressure_warning_seen: set[str] = set()

    def _set_vapor_transport_pO2_bar(
        self, value: object, *, floor_bar: object, admission: str = 'environment',
    ) -> None:
        from engines.builtin._common import (
            resolve_request_vacuum_floor_bar,
            resolve_transport_pO2_bar,
            transport_pO2_extrapolation_notice,
        )
        from simulator.chemistry.kernel.capabilities import ChemistryIntent
        from simulator.chemistry.kernel.dto import IntentRequest, ProviderAccountView

        if admission not in ('environment', 'observation'):
            raise ValueError(f'unsupported vapor_transport_pO2_admission={admission!r}')
        request = IntentRequest(
            intent=ChemistryIntent.VAPOR_PRESSURE,
            account_view=ProviderAccountView(
                accounts={}, species_formula_registry={},
            ),
            temperature_C=0.0, pressure_bar=0.0, fO2_log=None,
            control_inputs={
                'pO2_bar': float(value), 'vacuum_floor_bar': floor_bar,
                'pO2_admission': admission,
            },
        )
        try:
            resolved_floor = resolve_request_vacuum_floor_bar(request)
            resolved_pO2 = resolve_transport_pO2_bar(request)
        except ValueError as exc:
            raise ValueError(
                'vapor_transport_pO2_bar must be finite and > 0 and at least '
                f'the active environment floor; {exc}'
            ) from exc
        self._vapor_transport_pO2_bar = resolved_pO2
        self._vapor_transport_floor_bar = resolved_floor
        self._vapor_transport_pO2_admission = admission
        # Same notice the builtin and VapoRock vapour audits record. A positive
        # value below the numerical guard is kept; the flag stays with it.
        self._transport_pO2_extrapolation_notice = (
            transport_pO2_extrapolation_notice(request)
        )

    def _configure_subprocess_calc_mode(
        self, ambient_calc_mode: object | None
    ) -> None:
        settings = resolve_alphamelts_subprocess_settings(
            self._model, ambient_calc_mode
        )
        self._model = settings["model"]
        self._model_calc_mode = settings["model_calc_mode"]
        self._effective_subprocess_calc_mode = settings["effective_calc_mode"]
        self._subprocess_calc_mode_conflict = settings["calc_mode_conflict"]
        self._subprocess_model_error = settings["subprocess_model_error"]
        self._subprocess_calc_mode_configured = True

    def _initialize_vapor_transport(self, config: Mapping[str, object]) -> None:
        self._set_vapor_transport_pO2_bar(config.get(
            'vapor_transport_pO2_bar', DEFAULT_VACUUM_FLOOR_BAR,
        ), floor_bar=config.get(
            'vapor_transport_floor_bar', vacuum_floor_bar_for_environment(),
        ))
        self._configured_vapor_transport_pO2_bar = self._vapor_transport_pO2_bar
        self._configured_vapor_transport_floor_bar = self._vapor_transport_floor_bar

    def initialize(self, config: dict) -> bool:
        """
        Detect available alphaMELTS interfaces.

        Checks in order unless ``mode`` pins a transport:
        1. alphaMELTS binary in engines/alphamelts/
        2. alphaMELTS on system PATH
        3. PetThermoTools Python package
        """
        config = self._alphamelts_config(config)
        self.close()
        requested_mode = self._normalize_mode(config.get('mode'))
        self._mode = None
        self._engine_path = None
        self._binary_path = None
        self._engine_version = None
        self._pet_available = False
        self._pet_module = None
        self._pet_melts = None
        self._pet_payload_preloaded = False
        self._python_api_model = None
        # PetThermoTools remains opt-in until its compiled MELTSdynamic
        # runtime is installed and passes the native byte-identity gate.
        # When selected, it uses the same kill/respawn isolation primitive.
        self._pet_warm_enabled = bool(config.get('warm_worker', False))
        self._pet_warm_timeout_s = _validated_timeout_s(
            config.get(
                'petthermotools_warm_call_timeout_s',
                PETTHERMOTOOLS_WARM_CALL_TIMEOUT_S,
            )
        )
        self._redox_buffer = self._normalize_redox_buffer(
            config.get('fO2_buffer', config.get('redox_buffer')))
        self._fo2_offset = self._optional_float(config.get('fO2_offset'))
        self._fe3fet_ratio = self._normalize_fe3fet_ratio(
            config.get('Fe3Fet_Liq', config.get('fe3fet_ratio')))
        model_name = config.get('model', self._raw_model_name)
        self._raw_model_name = model_name
        self._model = str(model_name)
        effective_calc_mode = config.get('effective_calc_mode', _UNSET)
        if effective_calc_mode is _UNSET:
            self._configure_subprocess_calc_mode(
                config.get(
                    'ambient_calc_mode',
                    _ambient_calc_mode(),
                )
            )
        else:
            self._model_calc_mode = config.get('model_calc_mode')
            self._effective_subprocess_calc_mode = effective_calc_mode
            self._subprocess_calc_mode_conflict = bool(
                config.get('calc_mode_conflict', False)
            )
            self._subprocess_model_error = config.get(
                'subprocess_model_error'
            )
            self._subprocess_calc_mode_configured = True
        self._timeout_s = _validated_timeout_s(
            config.get('timeout_s', ALPHAMELTS_DEFAULT_TIMEOUT_S)
        )
        self._initialize_vapor_transport(config)
        resolved_mode = (
            resolve_alphamelts_transport_mode(config.get('mode'), backend=self)
            if requested_mode == 'python_api'
            else None
        )
        require_petthermotools = bool(
            config.get('require_petthermotools')
            or requested_mode == 'python_api'
        )
        require_subprocess = requested_mode == 'subprocess'

        if (
            self._mode is None
            and (requested_mode == 'python_api' or require_petthermotools)
        ):
            self._initialize_petthermotools(
                require_petthermotools=require_petthermotools
            )

        # Vapor-side delegate: lazy-init ONE real VapoRockBackend helper
        # (lowercase ``vaporock`` import lives inside ``VapoRockBackend``).
        # The helper is the tested adapter — it owns oxide projection, the
        # log10(bar)->Pa conversion, and the (g)-suffix normalisation — so
        # alphaMELTS does NOT re-implement any of that.  is_available() is
        # the real import gate (the old uppercase-module probe never
        # resolved against the lowercase ``vaporock`` upstream package).  The
        # INELIGIBLE_ACTIVE_BACKENDS guard only blocks selecting vaporock as
        # the *active standalone* backend; an internal helper is unaffected.
        if self._vaporock_helper is None:
            self._vaporock_helper = VapoRockBackend()
        with warnings.catch_warnings():
            # The helper warns once on a missing library; that becomes the
            # WARN below so we don't double-emit the upstream UserWarning.
            warnings.simplefilter('ignore', UserWarning)
            self._vaporock_helper.initialize({})
        self._vaporock_available = self._vaporock_helper.is_available()
        if not self._vaporock_available:
            from simulator.engine_local_config import warn_once_with_summary

            warn_once_with_summary(
                'simulator.melt_backend.alphamelts.vaporock_unavailable',
                'VapoRock vapor-melt library unavailable; alphaMELTS vapor '
                'pressures fall back to activity x Antoine rows; '
                'vapor_pressures_source records per-species Antoine-row '
                'provenance via vapor_pressure_source_label; '
                'fit_target=pure_component_psat is a fit target, not a '
                'first-principles evidence class.',
                stacklevel=2,
            )

        # Resolve discovery after the optional PetThermoTools pin has had its
        # existing first chance, then use that same result for cache settings.
        if resolved_mode is None:
            resolved_mode = resolve_alphamelts_transport_mode(
                config.get('mode'), backend=self
            )
        if self._mode is None and resolved_mode == 'subprocess':
            if self._engine_path is not None:
                self._mode = 'subprocess'
            elif require_subprocess:
                raise ImportError('AlphaMELTS subprocess transport unavailable')

        if self._mode is None and resolved_mode == 'python_api':
            self._initialize_petthermotools(
                require_petthermotools=require_petthermotools
            )

        return self._mode is not None

    def close(self) -> None:
        """Idempotently release transport-owned native resources."""
        if self._pet_worker is not None:
            self._pet_worker.close()
            self._pet_worker = None

    def _initialize_petthermotools(
        self,
        *,
        require_petthermotools: bool,
    ) -> None:
        try:
            self._python_api_model = resolve_alphamelts_python_api_model(
                self._raw_model_name
            )
        except ValueError as exc:
            raise AlphaMELTSConfigurationError(str(exc)) from exc
        try:
            self._pet_module = self._import_petthermotools()
            self._engine_version = None
            self._preload_petthermotools_payload(self._pet_module)
            if self._pet_warm_enabled:
                diagnostic_path = (
                    _regolith_diagnostics_root()
                    / 'petthermotools-diagnostics.log'
                )
                self._pet_worker = WarmEngineWorker(
                    name='PetThermoTools native operation',
                    bootstrap=_bootstrap_petthermotools_worker,
                    handler=_handle_petthermotools_request,
                    bootstrap_args=(self._melts_model_code(),),
                    startup_timeout_s=self._timeout_s,
                    call_timeout_s=self._pet_warm_timeout_s,
                    diagnostic_log_path=diagnostic_path,
                )
                try:
                    self._pet_worker.start()
                except EngineWorkerRemoteError as exc:
                    _reraise_petthermotools_startup_failure(exc)
            self._pet_available = True
            self._mode = 'python_api'
        except ImportError:
            self._pet_available = False
            self._pet_module = None
            self._pet_melts = None
            self._pet_payload_preloaded = False
            if self._pet_worker is not None:
                self._pet_worker.close()
                self._pet_worker = None
            self._pet_import_error = (
                'ImportError',
                'PetThermoTools Python path unavailable: '
                'petthermotools and meltsdynamic must both import',
            )
            if require_petthermotools:
                _, error_message = self._pet_import_error
                raise ImportError(error_message)

    def _alphamelts_config(self, config: dict) -> dict:
        if not isinstance(config, Mapping):
            return {}
        top_mode = config.get('mode')
        top_bridge = config.get('python_bridge')
        nested = config.get('alphamelts')
        if isinstance(nested, Mapping):
            merged = dict(config)
            merged.update(nested)
            if self._normalize_mode(top_mode) == 'subprocess':
                merged['mode'] = 'subprocess'
            if str(top_bridge or '').strip().lower() == 'subprocess':
                merged['python_bridge'] = 'subprocess'
            return merged
        return dict(config)

    def _normalize_mode(self, value) -> Optional[str]:
        if value is None or value == '':
            return None
        if str(value).lower() == 'auto':
            return None
        mode = str(value).strip().lower()
        aliases = {
            'petthermotools': 'python_api',
            'ptt': 'python_api',
            'python': 'python_api',
            'binary': 'subprocess',
        }
        mode = aliases.get(mode, mode)
        if mode not in {'python_api', 'subprocess'}:
            raise ValueError(f'unsupported AlphaMELTS mode: {value}')
        return mode

    def _optional_float(self, value) -> Optional[float]:
        if value is None or value == '':
            return None
        if not is_declared_real_scalar(value, allow_numeric_str=True):
            raise TypeError(f"must be numeric, not {type(value).__name__}")
        return float(value)

    def _normalize_redox_buffer(self, value) -> Optional[str]:
        if value is None or value == '':
            return None
        buffer = str(value).strip().upper()
        buffer = FE_REDOX_BUFFER_ALIASES.get(buffer, buffer)
        if buffer not in FE_REDOX_BUFFERS:
            raise ValueError(f'unsupported AlphaMELTS redox buffer: {value}')
        return buffer

    def _normalize_fe3fet_ratio(self, value) -> Optional[float]:
        ratio = self._optional_float(value)
        if ratio is None:
            return None
        if not 0.0 <= ratio <= 1.0:
            raise ValueError('Fe3Fet ratio must be in [0, 1]')
        return ratio

    def _import_petthermotools(self):
        try:
            return importlib.import_module('petthermotools')
        except ImportError:
            return importlib.import_module('PetThermoTools')

    def _preload_petthermotools_payload(self, module) -> None:
        loader = getattr(module, 'MELTSdynamic', None)
        if loader is None:
            try:
                meltsdynamic = importlib.import_module('meltsdynamic')
                loader = getattr(meltsdynamic, 'MELTSdynamic', None)
            except ImportError as exc:
                raise ImportError(
                    'PetThermoTools compiled MELTS payload missing: '
                    'cannot import meltsdynamic.MELTSdynamic'
                ) from exc
        if loader is None:
            raise ImportError(
                'PetThermoTools compiled MELTS payload missing: '
                'MELTSdynamic loader not found'
            )
        # Keep only the loader capability marker in the simulator process.
        # Constructing MELTSdynamic invokes native code, so the actual payload
        # is created by _run_petthermotools_worker behind its hard deadline.
        self._pet_melts = loader
        self._pet_payload_preloaded = True

    def _melts_model_code(self) -> int:
        return self._resolved_python_api_model()[1]

    def _resolved_python_api_model(self) -> tuple[str, int]:
        if self._python_api_model is None:
            raise AlphaMELTSConfigurationError(
                'AlphaMELTS Python API model was not resolved at initialization'
            )
        return self._python_api_model

    def _find_project_binary(self, engine_root: Path) -> Optional[Path]:
        if not engine_root.exists():
            return None
        binary_names = (
            'alphamelts2',
            'alphamelts_macos',
            'alphamelts_linux',
            'alphamelts_win64.exe',
        )
        for name in binary_names:
            direct = engine_root / name
            if direct.exists():
                return direct
        for child in sorted(engine_root.iterdir()):
            if not child.is_dir():
                continue
            for name in binary_names:
                candidate = child / name
                if candidate.exists():
                    return candidate
        return None

    def _discover_subprocess_transport(
        self,
    ) -> tuple[Optional[Path], Optional[Path]]:
        from simulator.engine_local_config import find_alphamelts_binary

        project_root = Path(__file__).parent.parent.parent
        engine_root = project_root / 'engines' / 'alphamelts'
        engine_path = engine_root / 'run_alphamelts.command'
        binary_path = find_alphamelts_binary(engine_root)
        if binary_path is None:
            binary_path = self._find_project_binary(engine_root)
        if engine_path.exists() or binary_path is not None:
            return (
                engine_path if engine_path.exists() else binary_path,
                binary_path,
            )

        try:
            # Metadata-only availability probe; its timeout selects no
            # equilibrium or freeze-gate curve.
            result = _run_alphamelts_subprocess(
                ['alphamelts', '--version'],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0:
                path = Path('alphamelts')
                return path, path
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass
        return None, None

    def is_available(self) -> bool:
        return self._mode is not None

    def get_engine_version(self) -> str:
        if self._engine_version:
            return self._engine_version
        if self._mode == 'subprocess':
            binary_version = self._subprocess_engine_version()
            if binary_version:
                self._engine_version = binary_version
                return self._engine_version
        if self._pet_module is not None:
            version = getattr(self._pet_module, '__version__', None)
            if version:
                self._engine_version = f'petthermotools {version}'
                return self._engine_version
        for package_name in ('petthermotools', 'PetThermoTools'):
            try:
                version = importlib.metadata.version(package_name)
                self._engine_version = f'{package_name} {version}'
                return self._engine_version
            except importlib.metadata.PackageNotFoundError:
                continue
        binary_version = self._subprocess_engine_version()
        if binary_version:
            self._engine_version = binary_version
            return self._engine_version
        return 'unavailable'

    def _subprocess_engine_version(self) -> Optional[str]:
        from simulator.engine_local_config import (
            _cache_version_label,
            _cache_version_for_binary,
            identity_for,
            warn_legacy_once,
        )

        config_identity = identity_for('alphamelts')
        binary = self._binary_path
        if binary is None or not Path(binary).is_file():
            return (
                config_identity.cache_version()
                if config_identity is not None
                else None
            )

        reported_version = (
            config_identity.version
            if config_identity is not None
            and _cache_version_label(
                'alphamelts', config_identity.version
            ) != 'alphaMELTS'
            else ""
        )
        if not reported_version:
            try:
                # Metadata-only version probe; this timeout cannot choose
                # thermodynamic output.
                result = _run_alphamelts_subprocess(
                    [str(binary), '--version'],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                text = (result.stdout or result.stderr).strip().splitlines()
                if result.returncode == 0 and text:
                    reported_version = text[0]
            except (OSError, subprocess.TimeoutExpired):
                pass
        cache_version = _cache_version_for_binary(
            'alphamelts', binary, reported_version
        )
        if cache_version is None:
            return (
                config_identity.cache_version()
                if config_identity is not None
                else None
            )
        if config_identity is None:
            warn_legacy_once(
                'alphamelts',
                'engines.local.toml absent; using the alphaMELTS binary '
                'SHA-256 identity for cache comparison',
            )
        return cache_version

    def capabilities(self) -> Dict[str, object]:
        caps = super().capabilities()
        caps['engine_version'] = self.get_engine_version()
        return caps

    def ledger_account_policies(self) -> tuple[Any, ...]:
        return ()

    def get_vapor_species(self) -> List[str]:
        if self._vaporock_available:
            assert self._vaporock_helper is not None
            return self._vaporock_helper.get_vapor_species()
        return ['Na', 'K', 'Fe', 'Mg', 'Ca', 'SiO', 'Mn', 'Cr']

    def equilibrate(self, temperature_C: float,
                    composition_kg: Optional[Dict[str, float]] = None,
                    fO2_log: Optional[float] = None,
                    pressure_bar: float = 1e-6,
                    *,
                    composition_mol: Optional[Dict[str, float]] = None,
                    composition_mol_by_account: Optional[Mapping[str, Mapping[str, float]]] = None,
                    species_formula_registry: Optional[Mapping[str, object]] = None,
                    redox_mode: Optional[str] = None,
                    subprocess_run_mode: AlphaMELTSSubprocessRunMode | str | None = None,
                    call_timeout_s: Optional[float] = None,
                    vapor_transport_pO2_bar: Optional[float] = None,
                    vapor_transport_floor_bar: Optional[float] = None,
                    vapor_transport_pO2_admission: str = 'environment',
                    ) -> EquilibriumResult:
        """
        Calculate thermodynamic equilibrium.

        Routes to the configured alphaMELTS transport.
        ``vapor_transport_pO2_bar`` overrides the configured gas environment
        for this call only; it does not change the intrinsic melt fO2.
        ``vapor_transport_floor_bar`` carries the environment owner's floor.
        ``vapor_transport_pO2_admission='observation'`` admits measured positive
        gas oxygen independently of that floor, through the shared resolver.
        """
        self._set_vapor_transport_pO2_bar(
            self._configured_vapor_transport_pO2_bar
            if vapor_transport_pO2_bar is None else vapor_transport_pO2_bar,
            floor_bar=(
                self._configured_vapor_transport_floor_bar
                if vapor_transport_floor_bar is None else vapor_transport_floor_bar
            ),
            admission=vapor_transport_pO2_admission,
        )
        if redox_mode not in (None, REDOX_MODE_NOT_AN_INPUT):
            raise ValueError(f'unsupported redox_mode={redox_mode!r}')
        if redox_mode == REDOX_MODE_NOT_AN_INPUT and fO2_log is not None:
            raise ValueError('not_an_input redox_mode requires fO2_log=None')
        redox_refusal = self._not_an_input_redox_refusal(
            redox_mode=redox_mode,
            composition_kg=composition_kg,
            composition_mol=composition_mol,
            composition_mol_by_account=composition_mol_by_account,
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            oxide_aliases=MELTS_OXIDE_ALIASES,
        )
        if redox_refusal is not None:
            return redox_refusal
        if (
            fO2_log is None
            and redox_mode != REDOX_MODE_NOT_AN_INPUT
            and not self.supports_intrinsic_fO2
        ):
            raise ValueError(
                'intrinsic closed-system fO2 is supported only by the '
                'ThermoEngine transport; other transports require an '
                'explicit absolute fO2_log'
            )
        composition_repair_notices: List[str] = []
        if composition_mol_by_account is not None:
            unsupported = self._unsupported_accounts(composition_mol_by_account)
            if unsupported:
                unsupported_diagnostics = self._out_of_domain_diagnostics(
                    temperature_C=temperature_C,
                    pressure_bar=pressure_bar,
                    fO2_log=fO2_log,
                    composition_mol=composition_mol,
                    composition_mol_by_account=composition_mol_by_account,
                    reason=OutOfDomainReason.FORBIDDEN_SPECIES.value,
                    repair_notices=composition_repair_notices,
                )
                return self._domain_gate_result(
                    temperature_C,
                    pressure_bar,
                    fO2_log,
                    [
                        'unsupported ledger accounts present: '
                        + ', '.join(
                            f'{account}={species}'
                            for account, species in sorted(unsupported.items())
                        )
                    ] + composition_repair_notices,
                    diagnostics=unsupported_diagnostics,
                    reason=OutOfDomainReason.FORBIDDEN_SPECIES,
                )
            composition_mol = {}
            for species, mol in composition_mol_by_account.get(
                'process.cleaned_melt', {}
            ).items():
                composition_mol[species] = (
                    composition_mol.get(species, 0.0) + float(mol))
        if composition_mol is not None:
            composition_kg = {
                species: float(mol)
                * resolve_species_formula(
                    species,
                    species_formula_registry,
                ).molar_mass_kg_per_mol()
                for species, mol in composition_mol.items()
                if float(mol) > 0.0
            }
        else:
            composition_kg = dict(composition_kg or {})

        total_input_kg = sum(
            float(mass_kg)
            for mass_kg in composition_kg.values()
            if math.isfinite(float(mass_kg)) and float(mass_kg) > 0.0
        )

        raw_comp_wt = self._composition_kg_to_wt_pct(composition_kg)
        crash_diagnostics = self._out_of_domain_diagnostics(
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            composition_wt_pct=raw_comp_wt,
            composition_mol=composition_mol,
            composition_mol_by_account=composition_mol_by_account,
            reason=(
                OutOfDomainReason.MAJOR_SUM.value if not raw_comp_wt else None
            ),
            repair_notices=composition_repair_notices,
        )
        if not raw_comp_wt:
            # No melt oxides supplied - the engine has nothing valid to act on.
            return self._emit_equilibrium_result(
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                warnings=composition_repair_notices,
                status='out_of_domain',
                diagnostics=crash_diagnostics,
            )
        domain_rejection = self._domain_gate(
            raw_comp_wt,
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            diagnostics=crash_diagnostics,
        )
        if domain_rejection is not None:
            domain_rejection.warnings.extend(
                notice for notice in composition_repair_notices
                if notice not in domain_rejection.warnings
            )
            return domain_rejection
        commissioning_warnings: List[str] = []
        commissioning_fields = self._apply_engine_commissioning(
            raw_comp_wt,
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            diagnostics=crash_diagnostics,
            warnings=commissioning_warnings,
        )
        comp_wt = self._normalize_composition_to_melts_basis(raw_comp_wt)
        crash_diagnostics = self._out_of_domain_diagnostics(
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            composition_wt_pct=raw_comp_wt,
            composition_melts_wt_pct=comp_wt,
            composition_mol=composition_mol,
            composition_mol_by_account=composition_mol_by_account,
            reason=OutOfDomainReason.NOT_CONVERGED.value,
            repair_notices=composition_repair_notices,
        )
        if commissioning_fields:
            crash_diagnostics.update(commissioning_fields)
        warnings = list(self._last_normalization_warnings)
        warnings.extend(commissioning_warnings)
        warnings.extend(
            notice for notice in composition_repair_notices
            if notice not in warnings
        )

        fo2_decision = imposed_absolute_fo2_without_iron_couple(
            comp_wt,
            oxide_aliases=MELTS_OXIDE_ALIASES,
            fO2_log=fO2_log,
            redox_mode=redox_mode,
            redox_buffer=self._redox_buffer,
            fo2_offset=self._fo2_offset,
        )
        if fo2_decision is not None and fo2_decision[0] == 'other_redox':
            result = other_redox_without_iron_couple_refusal(
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                components=fo2_decision[1],
            )
            result.warnings.extend(
                notice for notice in composition_repair_notices
                if notice not in result.warnings
            )
            return result
        gas_only_fo2_log = (
            None
            if fo2_decision is None
            else float(fO2_log)
        )

        prepared_kwargs: dict[str, Any] = {
            'temperature_C': temperature_C,
            'comp_wt': comp_wt,
            'fO2_log': fO2_log,
            'pressure_bar': pressure_bar,
            'warnings': warnings,
            'total_input_kg': total_input_kg,
            'crash_diagnostics': crash_diagnostics,
            'subprocess_run_mode': subprocess_run_mode,
            'redox_mode': redox_mode,
            'gas_only_fo2_log': gas_only_fo2_log,
        }
        if call_timeout_s is not None and self.backend_name == 'thermoengine':
            prepared_kwargs['call_timeout_s'] = float(call_timeout_s)
        return self._with_transport_oxygen_notice(
            self._equilibrate_prepared(**prepared_kwargs)
        )

    def _with_transport_oxygen_notice(
        self, result: EquilibriumResult,
    ) -> EquilibriumResult:
        notice = self._transport_pO2_extrapolation_notice
        if not notice:
            return result
        diagnostics = dict(result.diagnostics or {})
        diagnostics['transport_pO2_extrapolation_notice'] = notice
        result.diagnostics = diagnostics
        return result

    def _equilibrate_prepared(
        self,
        *,
        temperature_C: float,
        comp_wt: Mapping[str, float],
        fO2_log: Optional[float],
        pressure_bar: float,
        warnings: List[str],
        total_input_kg: float,
        crash_diagnostics: Mapping[str, object],
        redox_mode: Optional[str],
        subprocess_run_mode: AlphaMELTSSubprocessRunMode | str | None,
        gas_only_fo2_log: Optional[float] = None,
    ) -> EquilibriumResult:
        if self._mode == 'python_api':
            return self._equilibrate_python(
                temperature_C,
                comp_wt,
                fO2_log,
                pressure_bar,
                warnings,
                total_input_kg=total_input_kg,
                require_solved_fo2=(
                    redox_mode != REDOX_MODE_NOT_AN_INPUT
                    and gas_only_fo2_log is None
                ),
                crash_diagnostics=crash_diagnostics,
                redox_mode=redox_mode,
                gas_only_fo2_log=gas_only_fo2_log,
            )
        if self._mode == 'subprocess':
            subprocess_kwargs = {
                'total_input_kg': total_input_kg,
                'diagnostics': crash_diagnostics,
                'run_mode': _normalize_subprocess_run_mode(
                    subprocess_run_mode
                ),
            }
            if gas_only_fo2_log is not None:
                subprocess_kwargs['gas_only_fo2_log'] = gas_only_fo2_log
            if redox_mode is not None:
                subprocess_kwargs['redox_mode'] = redox_mode
            return self._equilibrate_subprocess(
                temperature_C, comp_wt, fO2_log, pressure_bar, warnings,
                **subprocess_kwargs,
            )
        # No PetThermoTools or binary -- the engine is not present.
        return self._emit_equilibrium_result(
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            warnings=warnings,
            status='unavailable',
        )

    def _mark_vapor_unavailable_without_fO2(
        self,
        eq: EquilibriumResult,
    ) -> EquilibriumResult:
        redox_fields = (
            'fO2_log',
            'requested_fO2_log',
            'printed_fO2_echo_log',
            'system_fO2_delta_QFM',
        )
        reported_fo2 = any(
            getattr(eq, field) is not None for field in redox_fields
        )

        def without_redox_values(value: object) -> object:
            if isinstance(value, Mapping):
                clean: dict[object, object] = {}
                for key, nested in value.items():
                    key_name = str(key).casefold()
                    if key_name in {
                        'fo2_output_status',
                        'fo2_output_status_reason',
                    }:
                        clean[key] = nested
                    elif any(
                        token in key_name
                        for token in ('fo2', 'qfm', 'buffer')
                    ):
                        clean[key] = None
                    else:
                        clean[key] = without_redox_values(nested)
                return clean
            if isinstance(value, list):
                return [without_redox_values(item) for item in value]
            if isinstance(value, tuple):
                return tuple(without_redox_values(item) for item in value)
            return value

        clean_diagnostics = without_redox_values(eq.diagnostics)
        if not isinstance(clean_diagnostics, dict):
            clean_diagnostics = {}
        clean_diagnostics['fO2_output_status'] = 'not_reported'
        clean_diagnostics.setdefault(
            'fO2_output_status_reason',
            'not_an_input_default_column' if reported_fo2 else 'not_an_input_mode',
        )
        eq.fO2_log = None
        eq.requested_fO2_log = None
        eq.printed_fO2_echo_log = None
        eq.system_fO2_delta_QFM = None
        eq.vapor_pressures_Pa = {}
        eq.vapor_pressures_source = {}
        eq.diagnostics = {
            **clean_diagnostics,
            'vapor_pressure_backend_status': 'not_attempted',
            'vapor_pressure_backend_status_reason': 'fO2_not_an_input',
            'authoritative_for_requested_vapor_pressure': False,
        }
        return self._fail_closed_on_clamped_operating_point(eq)

    def find_liquidus_solidus(self,
                              composition_kg: Optional[Dict[str, float]] = None,
                              fO2_log: float = -9.0,
                              pressure_bar: float = 1e-6,
                              *,
                              composition_mol: Optional[Dict[str, float]] = None,
                              composition_mol_by_account: Optional[
                                  Mapping[str, Mapping[str, float]]
                              ] = None,
                              species_formula_registry: Optional[
                                  Mapping[str, object]
                              ] = None,
                              min_T_C: float = 400.0,
                              max_T_C: float = 2200.0,
                              scan_step_C: float = 50.0,
                              tolerance_C: float = 2.0,
                              redox_state: RedoxState | None = None,
                              ) -> LiquidusSolidusResult:
        """Find solidus/liquidus when a liquid-fraction transport is live."""
        fO2_log, redox_state = normalize_redox_state(fO2_log, redox_state)
        if (
            self._mode in {'python_api', 'subprocess'}
            and redox_state is not None
            and redox_state.kind == 'buffer_offset'
        ):
            return LiquidusSolidusResult(
                status='unavailable',
                diagnostics={'reason': 'redox_state_not_expressible'},
            )
        if not self.is_available():
            return LiquidusSolidusResult(
                status='unavailable',
                warnings=(
                    f'{type(self).__name__} liquidus finder requires an '
                    'initialized transport',
                ),
            )

        composition_repair_notices: list[str] = []
        comp_wt_result = self._composition_for_liquidus_finder(
            composition_kg=composition_kg,
            composition_mol=composition_mol,
            composition_mol_by_account=composition_mol_by_account,
            species_formula_registry=species_formula_registry,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            min_T_C=min_T_C,
            repair_notices=composition_repair_notices,
        )
        if isinstance(comp_wt_result, LiquidusSolidusResult):
            return comp_wt_result
        comp_wt = comp_wt_result

        if self._mode == 'subprocess':
            # The subprocess has a native liquidus-start mode.  Keep it
            # explicit and separate from isothermal fraction samples: using
            # liquidus mode inside a temperature scan would repeat the same
            # liquidus equilibrium at every requested sample temperature.
            result = self.equilibrate(
                max(min_T_C, ALPHAMELTS_LIQUIDUS_SEED_TEMPERATURE_C),
                composition_kg=composition_kg,
                fO2_log=fO2_log,
                pressure_bar=pressure_bar,
                composition_mol=composition_mol,
                composition_mol_by_account=composition_mol_by_account,
                species_formula_registry=species_formula_registry,
                subprocess_run_mode=(
                    AlphaMELTSSubprocessRunMode.LIQUIDUS_FINDER
                ),
            )
            liquidus_C = result.liquidus_T_C
            if liquidus_C is None and result.status == 'ok':
                liquidus_C = result.temperature_C
            diagnostics = dict(result.diagnostics or {})
            for key in (
                'commissioning_notice',
                'authority',
                'certified_band',
            ):
                diagnostics.pop(key, None)
            warnings_out = [
                warning
                for warning in result.warnings
                if 'CommissioningNotice' not in warning
            ]
            warnings_out.extend(
                notice for notice in composition_repair_notices
                if notice not in warnings_out
            )
            evaluated_T_C: list[float] = []
            if liquidus_C is not None:
                evaluated_T_C.append(float(liquidus_C))
            executed_C = diagnostics.get('executed_temperature_C')
            if executed_C is not None:
                executed_T_C = float(executed_C)
                if not any(
                    math.isclose(
                        executed_T_C, temperature_C,
                        rel_tol=0.0, abs_tol=1.0e-9,
                    )
                    for temperature_C in evaluated_T_C
                ):
                    evaluated_T_C.append(executed_T_C)
            noticed: Optional[dict[str, object]] = None
            for temperature_C in evaluated_T_C:
                extra_warnings: List[str] = []
                fields = self._apply_engine_commissioning(
                    comp_wt,
                    temperature_C=temperature_C,
                    pressure_bar=pressure_bar,
                    fO2_log=fO2_log,
                    warnings=extra_warnings,
                )
                if fields is not None and noticed is None:
                    noticed = fields
                    warnings_out.extend(extra_warnings)
            if noticed is not None:
                notice = dict(noticed['commissioning_notice'])
                if evaluated_T_C:
                    notice['evaluated_temperature_C'] = [
                        min(evaluated_T_C),
                        max(evaluated_T_C),
                    ]
                diagnostics['commissioning_notice'] = notice
                diagnostics['authority'] = noticed['authority']
                diagnostics['certified_band'] = noticed['certified_band']
            return LiquidusSolidusResult(
                liquidus_T_C=liquidus_C,
                liquidus_T_K=(
                    liquidus_C + CELSIUS_TO_KELVIN_OFFSET
                    if liquidus_C is not None
                    else None
                ),
                liquid_fraction=result.liquid_fraction,
                status=result.status,
                warnings=tuple(warnings_out),
                diagnostics=diagnostics,
            )

        ptt_liquidus_C: Optional[float] = None
        ptt_warnings: tuple[str, ...] = ()
        if self._mode == 'python_api':
            ptt_liquidus_C, ptt_warnings = self._find_petthermotools_liquidus_C(
                comp_wt,
                pressure_bar=pressure_bar,
                seed_T_C=max(min_T_C, ALPHAMELTS_LIQUIDUS_SEED_TEMPERATURE_C),
            )
            if ptt_liquidus_C is None:
                return LiquidusSolidusResult(
                    status='unavailable',
                    warnings=(
                        *ptt_warnings,
                        'AlphaMELTS liquidus finder unavailable: '
                        'PetThermoTools findLiq did not return a temperature',
                        *composition_repair_notices,
                    ),
                )

        sample_warnings: list[str] = []
        evaluated_T_C: list[float] = []
        sample_commissioning: dict[str, object] | None = None

        def sample_fraction(temperature_C: float) -> float:
            nonlocal sample_commissioning
            try:
                sample_fO2_log = (
                    redox_state.log_fO2_at(
                        float(temperature_C) + CELSIUS_TO_KELVIN_OFFSET
                    )
                    if self._mode == 'thermoengine' and redox_state is not None
                    else fO2_log
                )
                result = self.equilibrate(
                    float(temperature_C),
                    composition_kg=composition_kg,
                    fO2_log=sample_fO2_log,
                    pressure_bar=pressure_bar,
                    composition_mol=composition_mol,
                    composition_mol_by_account=composition_mol_by_account,
                    species_formula_registry=species_formula_registry,
                )
            except Exception as exc:
                typed_failure = liquidus_sample_error_from_exception(exc)
                if typed_failure is None:
                    raise
                raise typed_failure from exc
            if result.status != 'ok':
                raise LiquidusSampleError(
                    result.status,
                    tuple(result.warnings),
                    dict(result.diagnostics or {}),
                )
            evaluated_T_C.append(float(temperature_C))
            notice = (result.diagnostics or {}).get('commissioning_notice')
            if notice is not None and sample_commissioning is None:
                sample_commissioning = {
                    'commissioning_notice': dict(notice),
                    'authority': result.diagnostics.get('authority'),
                    'certified_band': result.diagnostics.get('certified_band'),
                }
            for warning in result.warnings:
                if warning not in sample_warnings:
                    sample_warnings.append(warning)
            return float(result.liquid_fraction)

        result = find_liquidus_solidus_by_fraction(
            sample_fraction,
            min_T_C=min_T_C,
            max_T_C=max_T_C,
            scan_step_C=scan_step_C,
            tolerance_C=tolerance_C,
        )
        warnings_out = [*ptt_warnings, *result.warnings, *sample_warnings[:6]]
        warnings_out.extend(
            notice for notice in composition_repair_notices
            if notice not in warnings_out
        )
        if (
            ptt_liquidus_C is not None
            and
            result.status == 'ok'
            and result.liquidus_T_C is not None
            and abs(result.liquidus_T_C - ptt_liquidus_C)
            > max(5.0, tolerance_C * 2.0)
        ):
            warnings_out.append(
                'PetThermoTools findLiq differs from frac_M bisection: '
                f'findLiq={ptt_liquidus_C:.3f} C, '
                f'bisection={result.liquidus_T_C:.3f} C'
            )
        if ptt_liquidus_C is not None:
            native_T_C = float(ptt_liquidus_C)
            if not any(
                math.isclose(
                    native_T_C, temperature_C,
                    rel_tol=0.0, abs_tol=1.0e-9,
                )
                for temperature_C in evaluated_T_C
            ):
                evaluated_T_C.append(native_T_C)
            extra_warnings: List[str] = []
            native_fields = self._apply_engine_commissioning(
                comp_wt,
                temperature_C=native_T_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                warnings=extra_warnings,
            )
            if native_fields is not None and sample_commissioning is None:
                sample_commissioning = native_fields
            for warning in extra_warnings:
                if warning not in warnings_out:
                    warnings_out.append(warning)
        diagnostics_out = dict(result.diagnostics or {})
        if sample_commissioning is not None:
            notice = dict(sample_commissioning['commissioning_notice'])
            if evaluated_T_C:
                notice['evaluated_temperature_C'] = [
                    min(evaluated_T_C),
                    max(evaluated_T_C),
                ]
            diagnostics_out['commissioning_notice'] = notice
            diagnostics_out['authority'] = sample_commissioning['authority']
            diagnostics_out['certified_band'] = sample_commissioning[
                'certified_band'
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
            diagnostics=diagnostics_out,
        )

    def _parse_gate_cooling_row(
        self, system_output, phase_output, *, temperature_C, pressure_bar, fO2_log,
    ) -> LiquidFractionPathPoint:
        lines = [line.split() for line in system_output.splitlines() if line.strip()]
        header_index = next((i for i, row in enumerate(lines) if row[0] == 'index'), None)
        if header_index is None:
            raise ValueError('cooling path lacks system header')
        headers = lines[header_index]
        values = lines[-1]
        if len(values) != len(headers) or values[0] == 'index':
            raise ValueError('cooling path has no completed system row')
        row = dict(zip(headers, values))
        for field in ('Temperature', 'Pressure', 'mass', 'F', 'H', 'S', 'fO2(absolute)'):
            if not math.isfinite(float(row[field])):
                raise ValueError(f'cooling path non-finite {field}')
        # Native tables print T/P to 0.01 and log10 fO2 to 0.001.
        if (abs(float(row['Temperature']) - temperature_C) > ALPHAMELTS_SYSTEM_TABLE_T_TOLERANCE_C
                or abs(float(row['Pressure']) - pressure_bar) > .01
                or not math.isclose(float(row['fO2(absolute)']), fO2_log, rel_tol=0,
                                    abs_tol=ALPHAMELTS_FO2_ECHO_TOLERANCE_LOG10)):
            raise ValueError('cooling path did not apply requested T/P/fO2')
        phase_lines = phase_output.splitlines()
        indices = [i for i, line in enumerate(phase_lines) if line.startswith('index ')]
        if not indices:
            raise ValueError('cooling path lacks phase row')
        phase_block = '\n'.join(phase_lines[indices[-1]:])
        phase_header = phase_lines[indices[-1]].split()
        if (phase_header[1] != row['index']
                or abs(float(phase_header[5]) - temperature_C) > ALPHAMELTS_SYSTEM_TABLE_T_TOLERANCE_C):
            raise ValueError('cooling path system/phase rows disagree')
        phases = self._parse_phase_main_output(phase_block)
        instances = phases['phase_instances']
        for phase in instances:
            phase_thermodynamics = tuple(
                phase.get(key)
                for key in (
                    'enthalpy_J', 'entropy_J_K', 'solver_basis_mass_kg',
                )
            )
            if not all(
                value is not None and math.isfinite(float(value))
                for value in phase_thermodynamics
            ) or phase_thermodynamics[2] < 0:
                raise ValueError('cooling path invalid phase thermodynamics')
        masses = {name: data['reference_mass_kg']
                  for name, data in phases['phase_thermo'].items()}
        total_mass = sum(masses.values())
        fraction = float(row['F'])
        try:
            self._resolve_ok_liquid_fraction(
                liquid_fraction=fraction, phase_masses_kg=masses,
            )
        except LiquidFractionInvalidError as exc:
            raise ValueError('cooling path liquid fraction disagrees with phases') from exc
        if (not 0 <= fraction <= 1
                or abs(total_mass * 1000 - float(row['mass'])) > .001
                or (melt_regime(liquid_fraction=fraction, epsilon=0) is MeltRegime.FROZEN
                    and any(p['phase'] == 'liquid' for p in instances))):
            raise ValueError('cooling path liquid fraction disagrees with phases')
        return LiquidFractionPathPoint(
            temperature_C, fraction, phases['phase_compositions'].get('liquid', {}),
        )

    def gate_cooling_path(
        self, *, pressure_bar, fO2_log, composition_mol_by_account,
        species_formula_registry, redox_state=None,
    ) -> EquilibriumCrystallizationPathResult:
        """Batch cooling with carried native state, stopping at liquid disappearance."""
        if self._mode != 'subprocess':
            return EquilibriumCrystallizationPathResult(status='unavailable')
        fO2_log, redox_state = normalize_redox_state(fO2_log, redox_state)
        if redox_state is not None and redox_state.kind != 'absolute':
            return EquilibriumCrystallizationPathResult(
                status='unavailable', diagnostics={'reason': 'redox_state_not_expressible'},
            )
        if pressure_bar < ALPHAMELTS_SUBPROCESS_MIN_PRESSURE_BAR:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_PRESSURE_UNSUPPORTED, f'{pressure_bar:g} bar',
            )
        start_T_C, stop_T_C, step_C = 2200, 400, 10
        comp = self._composition_for_liquidus_finder(
            composition_kg=None, composition_mol=None,
            composition_mol_by_account=composition_mol_by_account,
            species_formula_registry=species_formula_registry,
            pressure_bar=pressure_bar, fO2_log=fO2_log, min_T_C=stop_T_C,
        )
        if isinstance(comp, LiquidusSolidusResult):
            return EquilibriumCrystallizationPathResult(
                status=comp.status, warnings=comp.warnings, diagnostics=comp.diagnostics,
            )
        # Same owner as _configure_subprocess_calc_mode. The model-tuple
        # resolver is not imported on this base; settings already resolve
        # the verified model and the ambient mode.
        ambient_calc_mode = _ambient_calc_mode()
        subprocess_settings = resolve_alphamelts_subprocess_settings(
            self._model, ambient_calc_mode
        )
        if subprocess_settings['subprocess_model_error'] is not None:
            raise ValueError(subprocess_settings['subprocess_model_error'])
        calc_mode = subprocess_settings['model_calc_mode']
        if ambient_calc_mode not in (None, calc_mode):
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_CALC_MODE_MISMATCH, 'ambient calculation mode mismatch',
            )
        path_warnings = []
        diagnostics = self._apply_engine_commissioning(
            comp, temperature_C=start_T_C, pressure_bar=pressure_bar,
            fO2_log=fO2_log, warnings=path_warnings,
        ) or {}
        step_cpu_budget_s = _validated_timeout_s(self._timeout_s)
        step_watchdog_s = max(
            ALPHAMELTS_GATE_STEP_WATCHDOG_S, 10 * step_cpu_budget_s,
        )
        path_cpu_budget_s = ALPHAMELTS_GATE_PATH_CPU_BUDGET_S
        path_watchdog_s = max(
            ALPHAMELTS_GATE_PATH_WATCHDOG_S, 10 * path_cpu_budget_s,
        )
        last_attempt_state = {
            'last_completed_temperature_C': None,
            'completed_rows': 0,
        }

        def run_attempt():
            points = []
            worker_process = {'process': None}
            last_attempt_state.update({
                'last_completed_temperature_C': None,
                'completed_rows': 0,
            })
            with tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                self._write_melts_file(
                    root / 'input.melts', comp, start_T_C, pressure_bar,
                    fO2_path='Absolute', fO2_offset=fO2_log,
                )
                with (root / 'input.melts').open('a') as stream:
                    stream.write(
                        f'Final Temperature: {stop_T_C}\n'
                        f'Increment Temperature: {-step_C}\n'
                        f'Final Pressure: {pressure_bar}\nIncrement Pressure: 0\n'
                    )
                env = os.environ.copy()
                env.update(
                    ALPHAMELTS_CALC_MODE=calc_mode,
                    ALPHAMELTS_RUN_MODE='isobaric',
                    ALPHAMELTS_DELTAT=str(-step_C),
                    ALPHAMELTS_MINT=str(stop_T_C),
                    ALPHAMELTS_MAXT=str(start_T_C),
                    ALPHAMELTS_CELSIUS_OUTPUT='true',
                )

                def interact(process, deadline):
                    worker_process['process'] = process
                    # Append chunks once: repeated str += made this 10k-read
                    # loop quadratic and obscured watchdog progress.
                    output_parts = {'stdout': [], 'stderr': []}
                    path_started = time.monotonic()
                    path_cpu_start = _gate_worker_cpu_sample(
                        process,
                        started_at=path_started,
                        cpu_usage_before=cpu_usage_before,
                    )[0]
                    worker_exited_normally = False
                    path_deadline = min(
                        deadline, path_started + path_watchdog_s,
                    )
                    with selectors.DefaultSelector() as selector:
                        selector.register(process.stdout, selectors.EVENT_READ, 'stdout')
                        selector.register(process.stderr, selectors.EVENT_READ, 'stderr')

                        def check_budgets(step_started, step_cpu_start):
                            now = time.monotonic()
                            # On Mac-Studio-256-1 (2026-12-06), psutil reported
                            # one thread at both ends of a c5 gate path and at
                            # the start of an s-type path (that worker exited
                            # before the end probe). For these supported paths
                            # CPU <= wall: a 20 CPU-s step cannot overrun before
                            # 20 s of step wall, and the 1800 CPU-s path cannot
                            # overrun before 1800 s of path wall. The next
                            # selector wait is capped at 0.1 s, so a silent
                            # one-thread worker can pass either threshold by at
                            # most about 0.1 CPU-s before this check. Both wall
                            # gates use time.monotonic. Avoid reads before the
                            # matching wall bound.
                            step_budget_reachable = (
                                step_cpu_start is not None
                                and now - step_started >= step_cpu_budget_s
                            )
                            path_budget_reachable = (
                                now - path_started >= path_cpu_budget_s
                            )
                            step_cpu = path_cpu = None
                            process_exited = False
                            if step_budget_reachable or path_budget_reachable:
                                current_cpu, process_exited = (
                                    _gate_worker_cpu_sample(
                                        process,
                                        started_at=step_started,
                                        cpu_usage_before=cpu_usage_before,
                                    )
                                )
                                if current_cpu is not None:
                                    if step_budget_reachable:
                                        step_cpu = _gate_cpu_seconds_since(
                                            current_cpu, step_cpu_start,
                                        )
                                    if path_budget_reachable:
                                        path_cpu = _gate_cpu_seconds_since(
                                            current_cpu, path_cpu_start,
                                        )
                            watchdog_expired = (
                                now - step_started >= step_watchdog_s
                                or now >= path_deadline
                            )
                            return (
                                step_cpu, path_cpu, watchdog_expired, now,
                                process_exited,
                            )

                        def menu(
                            command=None, *, step_cpu_start=None,
                        ):
                            nonlocal worker_exited_normally
                            parts = []
                            marker = 'Your choice:'
                            overlap = len(marker) - 1
                            carry = ''
                            step_started = time.monotonic()
                            if step_cpu_start is None:
                                step_cpu_start, process_exited = (
                                    _gate_worker_cpu_sample(
                                        process,
                                        started_at=step_started,
                                        cpu_usage_before=cpu_usage_before,
                                    )
                                )
                                if process_exited:
                                    raise ValueError(
                                        'cooling process exited before next step'
                                    )
                            step_deadline = min(
                                path_deadline, step_started + step_watchdog_s,
                            )

                            def consume_stdout(data):
                                nonlocal carry
                                output_parts['stdout'].append(data)
                                parts.append(data)
                                window = carry + data
                                carry = marker if marker in window else window[-overlap:]

                            def drain_ready_stdout():
                                while True:
                                    ready = selector.select(0)
                                    stdout_ready = [
                                        key for key, _ in ready
                                        if key.data == 'stdout'
                                    ]
                                    if not stdout_ready:
                                        return
                                    for key in stdout_ready:
                                        data = os.read(
                                            key.fileobj.fileno(), 65536,
                                        ).decode(errors='replace')
                                        if not data:
                                            _require_live_gate_worker(
                                                process,
                                                started_at=step_started,
                                                cpu_usage_before=cpu_usage_before,
                                            )
                                            raise ValueError(
                                                'cooling process ended before completed row'
                                            )
                                        consume_stdout(data)
                                        if marker in carry:
                                            return

                            if command is not None:
                                process.stdin.write(command)
                                process.stdin.flush()
                            while marker not in carry:
                                drain_ready_stdout()
                                if marker in carry:
                                    break
                                (
                                    step_cpu, path_cpu, watchdog_expired, now,
                                    process_exited,
                                ) = check_budgets(
                                    step_started,
                                    step_cpu_start,
                                )
                                if process_exited:
                                    worker_exited_normally = True
                                    stdout, stderr = process.communicate()
                                    if stdout:
                                        consume_stdout(stdout)
                                    if stderr:
                                        output_parts['stderr'].append(stderr)
                                    if marker in carry:
                                        break
                                    raise ValueError(
                                        'cooling process ended before completed row'
                                    )
                                # A completed prompt wins over a resource or
                                # watchdog sample. Drain immediately before
                                # raising so an already-finished step is kept.
                                if (
                                    (step_cpu is not None
                                     and step_cpu > step_cpu_budget_s)
                                    or watchdog_expired
                                ):
                                    drain_ready_stdout()
                                    if marker in carry:
                                        break
                                    if watchdog_expired:
                                        raise _GateEngineWatchdogTimeout(
                                            'alphamelts', path_cpu,
                                            call_wall_seconds=(
                                                max(0.0, now - path_started)
                                                if now >= path_deadline
                                                else max(0.0, now - step_started)
                                            ),
                                            call_cpu_seconds=(
                                                path_cpu if now >= path_deadline
                                                else step_cpu
                                            ),
                                        )
                                    if (
                                        step_cpu is not None
                                        and step_cpu > step_cpu_budget_s
                                    ):
                                        raise _GateEngineCpuBudgetExceeded(
                                            'alphamelts', step_cpu_budget_s,
                                            step_cpu, call_kind='gate_step',
                                        )
                                if (
                                    path_cpu is not None
                                    and path_cpu > path_cpu_budget_s
                                ):
                                    raise _GateEngineCpuBudgetExceeded(
                                        'alphamelts', path_cpu_budget_s,
                                        path_cpu,
                                        call_kind='gate_path_aggregate',
                                    )
                                remaining = step_deadline - time.monotonic()
                                events = selector.select(max(0.0, min(remaining, 0.1)))
                                for key, _ in events:
                                    data = os.read(key.fileobj.fileno(), 65536).decode(errors='replace')
                                    if not data:
                                        if key.data != 'stdout':
                                            drain_ready_stdout()
                                            if marker in carry:
                                                break
                                        _require_live_gate_worker(
                                            process,
                                            started_at=step_started,
                                            cpu_usage_before=cpu_usage_before,
                                        )
                                        raise ValueError('cooling process ended before completed row')
                                    output_parts[key.data].append(data)
                                    if key.data == 'stdout':
                                        parts.append(data)
                                        window = carry + data
                                        carry = marker if marker in window else window[-overlap:]
                            # A completion marker makes this step complete;
                            # the aggregate cap is checked before the next one.
                            return ''.join(parts)

                        menu()
                        menu('1\ninput.melts\n')
                        completed_rows = 0
                        for temperature in range(start_T_C, stop_T_C - 1, -step_C):
                            # The measured c5 worker had one thread at path
                            # start and end; the s-type worker had one thread
                            # at path start. With CPU <= wall, the aggregate
                            # cannot exceed its budget before that much wall
                            # time, so skip extra path samples until then. Each
                            # step still takes its own start sample below.
                            if time.monotonic() - path_started >= path_cpu_budget_s:
                                path_cpu_sample, process_exited = (
                                    _gate_worker_cpu_sample(
                                        process,
                                        started_at=path_started,
                                        cpu_usage_before=cpu_usage_before,
                                    )
                                )
                                if path_cpu_sample is not None:
                                    path_cpu = _gate_cpu_seconds_since(
                                        path_cpu_sample, path_cpu_start,
                                    )
                                    if path_cpu > path_cpu_budget_s:
                                        raise _GateEngineCpuBudgetExceeded(
                                            'alphamelts', path_cpu_budget_s,
                                            path_cpu,
                                            call_kind='gate_path_aggregate',
                                        )
                                if process_exited:
                                    raise ValueError(
                                        'cooling process exited before next step'
                                    )
                            step_cpu_start, process_exited = (
                                _gate_worker_cpu_sample(
                                    process,
                                    started_at=path_started,
                                    cpu_usage_before=cpu_usage_before,
                                )
                            )
                            if process_exited:
                                raise ValueError(
                                    'cooling process exited before next step'
                                )
                            output = menu(
                                '4\n1\n1\n' if not points else '4\n0\n2\n',
                                step_cpu_start=step_cpu_start,
                            )
                            _require_live_gate_worker(
                                process,
                                started_at=path_started,
                                cpu_usage_before=cpu_usage_before,
                            )
                            if ('Successful return from alphamelts' not in output
                                    or self._subprocess_failure_reason(output)):
                                raise ValueError('incomplete cooling path: native convergence failure')
                            # A killed process can leave a system row without
                            # its phase block. Do not parse a signal-killed
                            # worker's partial tables (the old path raised
                            # KeyError for row id 24 here).
                            _require_live_gate_worker(
                                process,
                                started_at=path_started,
                                cpu_usage_before=cpu_usage_before,
                            )
                            system_lines = (root / 'System_main_tbl.txt').read_text().splitlines()
                            header = next((line for line in system_lines if line.startswith('index ')), None)
                            if header is None:
                                raise ValueError('cooling path lacks completed system output')
                            rows = [line for line in system_lines if line.split() and line.split()[0].isdigit()]
                            if len(rows) - completed_rows != (2 if points else 1):
                                raise ValueError('cooling path missing completed rows')
                            completed_rows = len(rows)
                            new_rows = rows[-(2 if points else 1):]
                            phase_blocks = re.split(r'(?m)(?=^index )',
                                                    (root / 'Phase_main_tbl.txt').read_text())
                            blocks = {block.split()[1]: block for block in phase_blocks
                                      if block.startswith('index ')}
                            for index, row in enumerate(new_rows):
                                row_id = row.split()[0]
                                phase_block = _gate_phase_block_for_system_row(
                                    blocks, row_id,
                                )
                                expected_T = points[-1].temperature_C if points and index == 0 else temperature
                                point = self._parse_gate_cooling_row(
                                    header + '\n' + row, phase_block,
                                    temperature_C=expected_T, pressure_bar=pressure_bar, fO2_log=fO2_log,
                                )
                            if not points and melt_regime(
                                liquid_fraction=point.liquid_fraction, epsilon=0,
                            ) is not MeltRegime.MOLTEN:
                                raise ValueError('cooling start is not superliquidus')
                            points.append(point)
                            last_attempt_state['last_completed_temperature_C'] = (
                                point.temperature_C
                            )
                            last_attempt_state['completed_rows'] = len(points)
                            if melt_regime(
                                liquid_fraction=point.liquid_fraction, epsilon=0,
                            ) is MeltRegime.FROZEN:
                                break
                        if worker_exited_normally:
                            stdout = stderr = ''
                        else:
                            process.stdin.write('x\n')
                            process.stdin.flush()
                            stdout, stderr = process.communicate(
                                timeout=max(.001, path_deadline-time.monotonic()),
                            )
                        return ''.join(output_parts['stdout']) + stdout, ''.join(output_parts['stderr']) + stderr

                try:
                    cpu_usage_before = resource.getrusage(
                        resource.RUSAGE_CHILDREN,
                    )
                    call_started = time.monotonic()
                    result = _run_alphamelts_subprocess(
                        [str(self._binary_path or self._engine_path), '1'], cwd=tmpdir,
                        input='', env=env, timeout=path_watchdog_s, interact=interact,
                    )
                except subprocess.TimeoutExpired as exc:
                    process = worker_process['process']
                    if process is not None:
                        process.poll()
                    call_cpu = reaped_child_cpu_seconds_since(cpu_usage_before)
                    raise _GateEngineWatchdogTimeout(
                        'alphamelts', call_cpu,
                        call_wall_seconds=max(
                            0.0, time.monotonic() - call_started,
                        ),
                        call_cpu_seconds=call_cpu,
                    ) from exc
                if result.returncode < 0:
                    # A process that exits by signal has not hit the wall
                    # deadline. Do not retry it as if the engine hung.
                    signal_name = _signal_name(result.returncode)
                    if signal_is_binary_fault(signal_name):
                        raise ValueError(
                            f'AlphaMELTS worker exited after native {signal_name}'
                        )
                    call_cpu = reaped_child_cpu_seconds_since(cpu_usage_before)
                    if call_cpu is None:
                        process = worker_process['process']
                        if process is not None:
                            process.poll()
                        call_cpu = reaped_child_cpu_seconds_since(
                            cpu_usage_before,
                        )
                    raise _GateEngineEnvironmentRefusal(
                        'alphamelts',
                        attempt_count=1,
                        cpu_seconds_consumed=None,
                        reason='gate_engine_worker_exited',
                        last_call_wall_seconds=max(
                            0.0, time.monotonic() - call_started,
                        ),
                        last_call_cpu_seconds=call_cpu,
                    )
                # Studio psutil measurements found one thread at the c5 path's
                # start and end, and at the s-type path's start. Thus CPU <=
                # wall for the measured worker: the 1800 CPU-s aggregate can
                # only cross its ceiling after 1800 s of wall. Sample after
                # reaping only when that classification can affect the call.
                if time.monotonic() - call_started >= path_cpu_budget_s:
                    call_cpu = reaped_child_cpu_seconds_since(cpu_usage_before)
                    if call_cpu is None:
                        process = worker_process['process']
                        returncode = _require_live_gate_worker(
                            process,
                            started_at=call_started,
                            cpu_usage_before=cpu_usage_before,
                        )
                        if returncode is None:
                            raise _GateEngineCpuMeasurementUnavailable(
                                'alphamelts',
                            )
                        call_cpu = reaped_child_cpu_seconds_since(
                            cpu_usage_before,
                        )
                    if call_cpu is not None and call_cpu > path_cpu_budget_s:
                        raise _GateEngineCpuBudgetExceeded(
                            'alphamelts', path_cpu_budget_s, call_cpu,
                            call_kind='gate_path_aggregate',
                        )
                if (result.returncode != 0 or not points
                        or melt_regime(
                            liquid_fraction=points[-1].liquid_fraction, epsilon=0,
                        ) is not MeltRegime.FROZEN):
                    raise ValueError('incomplete cooling path: no checked solidus')
                return points, result

        try:
            points, result = run_gate_engine_with_watchdog_retries(
                'alphamelts', run_attempt,
            )
        except _GateEngineCpuBudgetExceeded as exc:
            return EquilibriumCrystallizationPathResult(
                status='not_converged',
                warnings=(*path_warnings, 'AlphaMELTS gate CPU budget exceeded'),
                diagnostics={
                    **diagnostics,
                    'backend_status': 'not_converged',
                    'backend_status_reason': 'gate_engine_cpu_budget_exceeded',
                    'reason': 'gate_engine_cpu_budget_exceeded',
                    'call_kind': exc.call_kind,
                    'cpu_budget_s': exc.budget_s,
                },
            )
        except (ValueError, OSError, IndexError) as exc:
            return EquilibriumCrystallizationPathResult(
                status='not_converged', warnings=(*path_warnings, str(exc)),
                diagnostics={**diagnostics, 'reason': 'incomplete_cooling_path',
                             **last_attempt_state},
            )
        bounds = _equilibrium_path_from_cooling(tuple(points), step_C=step_C)
        if bounds.status != 'ok':
            return bounds
        diagnostics.update(bounds.diagnostics)
        if 'accepted, but non-optimal' in result.stdout:
            diagnostics['numerical_path_warning'] = 'accepted, but non-optimal equilibria'
        return replace(
            bounds, diagnostics=diagnostics,
            warnings=(*path_warnings, *((diagnostics['numerical_path_warning'],)
                                      if 'numerical_path_warning' in diagnostics else ())),
        )

    def _unapplied_absolute_fo2_result(
        self,
        *,
        temperature_C: float,
        pressure_bar: float,
        fO2_log: Optional[float],
        transport: str,
        warnings: Optional[List[str]] = None,
    ) -> EquilibriumResult:
        message = (
            f'AlphaMELTS {transport} refused absolute fO2_log={fO2_log:g}: '
            'the transport exposes only initialization-time redox controls'
        )
        diagnostics = self._diagnostics_with_backend_status_reason(
            {
                'requested_fO2_log': float(fO2_log),
                'fO2_transport': str(transport),
                'authoritative_for_requested_conditions': False,
            },
            backend_status='out_of_domain',
            reason=ALPHAMELTS_REASON_FO2_CONSTRAINT_UNAPPLIED,
            message=message,
        )
        return self._emit_equilibrium_result(
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            warnings=[*(warnings or []), message],
            status='out_of_domain',
            diagnostics=diagnostics,
        )

    def _unsupported_accounts(
        self,
        composition_mol_by_account: Mapping[str, Mapping[str, float]],
    ) -> Dict[str, List[str]]:
        unsupported = {
            str(account): sorted(
                str(species)
                for species, mol in (species_mol or {}).items()
                if float(mol) > 0.0
            )
            for account, species_mol in composition_mol_by_account.items()
            if str(account) != 'process.cleaned_melt'
        }
        return {account: species for account, species in unsupported.items()
                if species}

    def _resolve_ok_liquid_fraction(
        self,
        *,
        liquid_fraction: Optional[float],
        phase_masses_kg: Mapping[str, float],
    ) -> float:
        computed = liquid_fraction_from_phase_masses(phase_masses_kg)
        if computed is None:
            raise LiquidFractionInvalidError('liquid_fraction_missing')
        if liquid_fraction is not None:
            try:
                supplied = float(liquid_fraction)
            except (TypeError, ValueError) as exc:
                raise LiquidFractionInvalidError(
                    f'liquid_fraction_invalid: {liquid_fraction!r}'
                ) from exc
            if not math.isfinite(supplied):
                raise LiquidFractionInvalidError(
                    f'liquid_fraction_invalid: {liquid_fraction!r}'
                )
            if not math.isclose(
                supplied, computed, rel_tol=1e-6, abs_tol=1e-6
            ):
                raise LiquidFractionInvalidError(
                    'liquid_fraction_mismatch: '
                    f'supplied={supplied!r} phase_masses={computed!r}'
                )
        return computed

    def _emit_equilibrium_result(
        self,
        *,
        temperature_C: float,
        pressure_bar: float,
        fO2_log: float,
        requested_temperature_C: Optional[float] = None,
        phases_present: Optional[List[str]] = None,
        phase_masses_kg: Optional[Mapping[str, float]] = None,
        phase_species_mol: Optional[Mapping[str, Mapping[str, float]]] = None,
        phase_species_kg: Optional[Mapping[str, Mapping[str, float]]] = None,
        phase_instances: Optional[List[Mapping[str, object]]] = None,
        liquid_fraction: Optional[float] = None,
        liquid_composition_wt_pct: Optional[Mapping[str, float]] = None,
        liquid_viscosity_Pa_s: Optional[float] = None,
        liquid_density_kg_m3: Optional[float] = None,
        system_enthalpy: Optional[float] = None,
        system_entropy: Optional[float] = None,
        system_volume: Optional[float] = None,
        system_heat_capacity_Cp: Optional[float] = None,
        system_dVdP: Optional[float] = None,
        system_dVdT: Optional[float] = None,
        system_fO2_delta_QFM: Optional[float] = None,
        system_solid_density_rhos: Optional[float] = None,
        system_phi: Optional[float] = None,
        system_chisqr: Optional[float] = None,
        phase_thermo: Optional[Mapping[str, Mapping[str, object]]] = None,
        phase_compositions: Optional[Mapping[str, Mapping[str, float]]] = None,
        chem_potentials: Optional[Mapping[str, Mapping[str, object]]] = None,
        phase_affinities: Optional[Mapping[str, Mapping[str, object]]] = None,
        solid_composition_wt_pct: Optional[Mapping[str, float]] = None,
        bulk_composition_wt_pct: Optional[Mapping[str, float]] = None,
        activity_coefficients: Optional[Mapping[str, float]] = None,
        vapor_pressures_Pa: Optional[Mapping[str, float]] = None,
        vapor_pressures_source: Optional[Mapping[str, str]] = None,
        requested_fO2_log: Optional[float] = None,
        printed_fO2_echo_log: Optional[float] = None,
        warnings: Optional[List[str]] = None,
        status: str = 'ok',
        diagnostics: Optional[Mapping[str, object]] = None,
    ) -> EquilibriumResult:
        phase_masses = dict(phase_masses_kg or {})
        result_status = str(status)
        result_diagnostics = dict(diagnostics or {})
        reported_activities = dict(activity_coefficients or {})
        activity_diagnostics, activity_notices = (
            self._activity_diagnostic_payload(reported_activities)
        )
        result_diagnostics.update(activity_diagnostics)
        result_warnings = list(warnings or [])
        result_warnings.extend(
            notice for notice in activity_notices if notice not in result_warnings
        )
        resolved_liquid_fraction = liquid_fraction
        if result_status == 'ok':
            resolved_liquid_fraction = self._resolve_ok_liquid_fraction(
                liquid_fraction=resolved_liquid_fraction,
                phase_masses_kg=phase_masses,
            )
        if (
            result_status == 'ok'
            and self._requested_operating_point_non_authoritative(result_diagnostics)
        ):
            result_status = 'out_of_domain'
            result_diagnostics['backend_status'] = 'out_of_domain'
            result_diagnostics.setdefault(
                'backend_status_reason',
                'clamped_operating_point',
            )
        result_diagnostics.setdefault('backend_name', self.backend_name)
        engine_version = (
            self.get_engine_version()
            if result_status == 'ok'
            else self._engine_version or 'unavailable'
        )
        result_diagnostics.setdefault('engine_version', engine_version)
        result = EquilibriumResult(
            temperature_C=float(temperature_C),
            pressure_bar=float(pressure_bar),
            fO2_log=(None if fO2_log is None else float(fO2_log)),
            phases_present=list(phases_present or []),
            phase_masses_kg=phase_masses,
            phase_species_mol={
                str(phase): dict(species)
                for phase, species in dict(phase_species_mol or {}).items()
            },
            phase_species_kg={
                str(phase): dict(species)
                for phase, species in dict(phase_species_kg or {}).items()
            },
            phase_compositions={
                str(phase): dict(composition)
                for phase, composition in dict(phase_compositions or {}).items()
            },
            liquid_fraction=resolved_liquid_fraction,
            liquid_composition_wt_pct=dict(liquid_composition_wt_pct or {}),
            liquid_viscosity_Pa_s=(
                None
                if liquid_viscosity_Pa_s is None
                else float(liquid_viscosity_Pa_s)
            ),
            activity_coefficients=reported_activities,
            vapor_pressures_Pa=dict(vapor_pressures_Pa or {}),
            vapor_pressures_source=dict(vapor_pressures_source or {}),
            warnings=result_warnings,
            status=result_status,
            diagnostics=result_diagnostics,
            requested_temperature_C=(
                None
                if requested_temperature_C is None
                else float(requested_temperature_C)
            ),
            liquid_density_kg_m3=(
                None
                if liquid_density_kg_m3 is None
                else float(liquid_density_kg_m3)
            ),
            system_enthalpy=system_enthalpy,
            system_entropy=system_entropy,
            system_volume=system_volume,
            system_heat_capacity_Cp=system_heat_capacity_Cp,
            system_dVdP=system_dVdP,
            system_dVdT=system_dVdT,
            system_fO2_delta_QFM=system_fO2_delta_QFM,
            system_solid_density_rhos=system_solid_density_rhos,
            system_phi=system_phi,
            system_chisqr=system_chisqr,
            phase_thermo={
                str(phase): dict(values)
                for phase, values in dict(phase_thermo or {}).items()
            },
            chem_potentials=(
                None
                if chem_potentials is None
                else {
                    str(phase): dict(values)
                    for phase, values in chem_potentials.items()
                }
            ),
            phase_affinities=(
                None
                if phase_affinities is None
                else {
                    str(phase): dict(values)
                    for phase, values in phase_affinities.items()
                }
            ),
            solid_composition_wt_pct=dict(solid_composition_wt_pct or {}),
            bulk_composition_wt_pct=dict(bulk_composition_wt_pct or {}),
            phase_instances=[dict(instance) for instance in phase_instances or []],
            requested_fO2_log=(
                None
                if requested_fO2_log is None
                else float(requested_fO2_log)
            ),
            printed_fO2_echo_log=(
                None
                if printed_fO2_echo_log is None
                else float(printed_fO2_echo_log)
            ),
        )
        result.backend_name = self.backend_name
        result.engine_version = str(result_diagnostics['engine_version'])
        return result

    @staticmethod
    def _merge_diagnostics(
        *diagnostics: Optional[Mapping[str, object]],
    ) -> dict[str, object]:
        payload: dict[str, object] = {}
        for item in diagnostics:
            payload.update(dict(item or {}))
        return payload

    @staticmethod
    def _requested_operating_point_non_authoritative(
        diagnostics: Mapping[str, object],
    ) -> bool:
        return (
            bool(diagnostics.get('operating_point_clamped'))
            or diagnostics.get('authoritative_for_requested_conditions') is False
        )

    def _fail_closed_on_clamped_operating_point(
        self,
        result: EquilibriumResult,
    ) -> EquilibriumResult:
        diagnostics = dict(result.diagnostics or {})
        if (
            result.status == 'ok'
            and self._requested_operating_point_non_authoritative(diagnostics)
        ):
            result.status = 'out_of_domain'
            diagnostics['backend_status'] = 'out_of_domain'
            diagnostics.setdefault(
                'backend_status_reason',
                'clamped_operating_point',
            )
            result.diagnostics = diagnostics
        return result

    @staticmethod
    def _clamped_operating_point_context(
        *,
        requested_temperature_C: float,
        requested_pressure_bar: float,
        solved_temperature_C: float,
        solved_pressure_bar: float,
        transport: str,
        warnings: Optional[List[str]] = None,
    ) -> tuple[dict[str, object], list[str]]:
        result_warnings = list(warnings or [])
        requested_T = float(requested_temperature_C)
        requested_P = float(requested_pressure_bar)
        solved_T = float(solved_temperature_C)
        solved_P = float(solved_pressure_bar)
        temperature_clamped = not math.isclose(
            requested_T, solved_T, rel_tol=0.0, abs_tol=1.0e-12)
        pressure_clamped = not math.isclose(
            requested_P, solved_P, rel_tol=0.0, abs_tol=1.0e-12)
        if not (temperature_clamped or pressure_clamped):
            return {}, result_warnings

        diagnostics = {
            'operating_point_clamped': True,
            'operating_point_transport': str(transport),
            'temperature_clamped': temperature_clamped,
            'pressure_clamped': pressure_clamped,
            'requested_temperature_C': requested_T,
            'requested_pressure_bar': requested_P,
            'solved_temperature_C': solved_T,
            'solved_pressure_bar': solved_P,
            'authoritative_for_requested_conditions': False,
            'authoritative_for_solved_conditions': True,
        }
        pieces = []
        if temperature_clamped:
            pieces.append(
                f'T_C requested={requested_T:g} solved={solved_T:g}')
        if pressure_clamped:
            pieces.append(
                f'P_bar requested={requested_P:g} solved={solved_P:g}')
        result_warnings.append(
            'AlphaMELTS solved at clamped operating point via '
            f'{transport}: ' + ', '.join(pieces)
        )
        return diagnostics, result_warnings

    def _out_of_domain_diagnostics(
        self,
        *,
        temperature_C: float,
        pressure_bar: float,
        fO2_log: Optional[float],
        composition_wt_pct: Optional[Mapping[str, float]] = None,
        composition_melts_wt_pct: Optional[Mapping[str, float]] = None,
        composition_mol: Optional[Mapping[str, float]] = None,
        composition_mol_by_account: Optional[
            Mapping[str, Mapping[str, float]]
        ] = None,
        reason: str | None = None,
        repair_notices: Optional[List[str]] = None,
    ) -> dict[str, object]:
        crash_point: dict[str, object] = {
            'temperature_C': float(temperature_C),
            'pressure_bar': float(pressure_bar),
            'composition_wt_pct': self._finite_positive_mapping(
                composition_wt_pct or {},
                field='composition_wt_pct',
                repair_notices=repair_notices,
            ),
            'composition_mol': self._finite_positive_mapping(
                composition_mol or {},
                field='composition_mol',
                repair_notices=repair_notices,
            ),
        }
        if fO2_log is not None:
            crash_point['fO2_log'] = float(fO2_log)
        melts_wt = self._finite_positive_mapping(
            composition_melts_wt_pct or {},
            field='composition_melts_wt_pct',
            repair_notices=repair_notices,
        )
        if melts_wt:
            crash_point['composition_melts_wt_pct'] = melts_wt
        by_account = self._finite_positive_nested_mapping(
            composition_mol_by_account or {},
            repair_notices=repair_notices,
        )
        if by_account:
            crash_point['composition_mol_by_account'] = by_account
        payload: dict[str, object] = {
            'backend_status': 'out_of_domain',
            'out_of_domain_crash_point': crash_point,
        }
        if reason is not None:
            reason_code = str(reason)
            payload['backend_status_reason'] = reason_code
            _annotate_alphamelts_backend_failure(
                payload,
                reason_code=reason_code,
                backend_status='out_of_domain',
            )
        return payload

    @staticmethod
    def _diagnostics_with_backend_status_reason(
        diagnostics: Optional[Mapping[str, object]],
        *,
        backend_status: str,
        reason: OutOfDomainReason | str,
        message: str | None = None,
    ) -> dict[str, object]:
        payload = dict(diagnostics or {})
        payload.setdefault('backend_status', backend_status)
        structured_reason = reason_value(reason)
        if structured_reason is not None:
            payload['backend_status_reason'] = structured_reason
            reason_message = (
                message
                or ALPHAMELTS_BACKEND_FAILURE_MESSAGES.get(structured_reason)
            )
            _annotate_alphamelts_backend_failure(
                payload,
                reason_code=structured_reason,
                backend_status=backend_status,
                message=reason_message,
            )
        return payload

    @staticmethod
    def _finite_positive_mapping(
        values: Mapping[str, float],
        *,
        field: str = 'composition',
        repair_notices: Optional[List[str]] = None,
    ) -> dict[str, float]:
        result: dict[str, float] = {}
        for species, raw in values.items():
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(value) or value <= 0.0:
                if repair_notices is not None:
                    reason = 'nonfinite' if not math.isfinite(value) else 'nonpositive'
                    notice = (
                        'SR15:alphamelts_composition_mapping_repaired '
                        f'producer=AlphaMELTS field={field} '
                        f'species={str(species)!r} action=dropped reason={reason}'
                    )
                    if notice not in repair_notices:
                        repair_notices.append(notice)
                continue
            result[str(species)] = value
        return result

    @classmethod
    def _finite_positive_nested_mapping(
        cls,
        values: Mapping[str, Mapping[str, float]],
        *,
        repair_notices: Optional[List[str]] = None,
    ) -> dict[str, dict[str, float]]:
        result: dict[str, dict[str, float]] = {}
        for account, species_mol in values.items():
            cleaned = cls._finite_positive_mapping(
                species_mol or {},
                field=f'composition_mol_by_account[{account}]',
                repair_notices=repair_notices,
            )
            if cleaned:
                result[str(account)] = cleaned
        return result

    def _composition_kg_to_wt_pct(self, composition_kg: Mapping[str, float]) -> dict:
        total = sum(float(value) for value in composition_kg.values()
                    if float(value) > 0.0)
        if total <= 0.0:
            return {}
        return {
            species: float(value) / total * 100.0
            for species, value in composition_kg.items()
            if float(value) > 0.0
        }

    def _canonical_sio2_wt_pct(self, comp_wt: Mapping[str, float]) -> float:
        sio2 = 0.0
        for raw_name, raw_wt in comp_wt.items():
            wt = float(raw_wt)
            if wt <= 0.0:
                continue
            if self._canonical_oxide_name(raw_name) == 'SiO2':
                sio2 += wt
        return sio2

    def _apply_engine_commissioning(
        self,
        comp_wt: Mapping[str, float],
        *,
        temperature_C: float,
        pressure_bar: float,
        fO2_log: Optional[float],
        diagnostics: Optional[Mapping[str, object]] = None,
        warnings: Optional[List[str]] = None,
    ) -> Optional[dict[str, object]]:
        """Certified-band notice. Call-local; never retained on the backend.

        Out of the project-owned certified SiO2/T band the engine still
        runs: a notice with authority=extrapolated and certified_band is
        attached. ``observed_crash_floor_wt_pct`` is metadata only; an
        actual AlphaMELTS subprocess death below that floor is annotated
        on the typed engine_crash already produced by the base path. The
        assessment's below-floor result is carried into the transport
        diagnostics so its preflight and crash paths reuse this decision.
        """
        assessment = assess_engine_commissioning(
            self.backend_name,
            sio2_wt_pct=self._canonical_sio2_wt_pct(comp_wt),
            temperature_K=float(temperature_C) + CELSIUS_TO_KELVIN_OFFSET,
        )
        pending: dict[str, object] = {}
        if assessment.below_crash_floor:
            crash_floor = (
                assessment.spec.sio2_wt_pct.observed_crash_floor_wt_pct
            )
            if crash_floor is not None:
                pending.update({
                    'below_crash_floor': True,
                    'sio2_crash_floor_wt_pct': float(crash_floor),
                })
        notice = assessment.notice
        if notice is not None:
            notice = dict(notice)
            pending.update({
                'commissioning_notice': notice,
                'authority': notice['authority'],
                'certified_band': notice['certified_band'],
            })
        if not pending:
            return None
        if isinstance(diagnostics, dict):
            for key, value in pending.items():
                diagnostics.setdefault(key, value)
        if warnings is not None and notice is not None:
            warnings.append(
                'CommissioningNotice: out of certified band; '
                f"authority={notice['authority']}; engine will run"
            )
        return pending

    def _domain_gate(self, comp_wt: Mapping[str, float], *,
                     temperature_C: float,
                     pressure_bar: float,
                     fO2_log: Optional[float],
                     diagnostics: Optional[Mapping[str, object]] = None,
                     ) -> Optional[EquilibriumResult]:
        canonical_wt: Dict[str, float] = {}
        non_oxides: List[str] = []
        unrecognised: List[str] = []
        for raw_name, raw_wt in comp_wt.items():
            wt = float(raw_wt)
            if wt <= 0.0:
                continue
            oxide = self._canonical_oxide_name(raw_name)
            if oxide is None:
                if self._is_non_oxide_species_name(raw_name):
                    non_oxides.append(str(raw_name))
                else:
                    unrecognised.append(str(raw_name))
                continue
            canonical_wt[oxide] = canonical_wt.get(oxide, 0.0) + wt

        major_pct = sum(canonical_wt.values())
        reasons: List[str] = []
        reason: OutOfDomainReason | None = None
        # t-894: the published SiO2 [30, 80] wt% window is a commissioning
        # band (predict-and-flag), not a pre-equilibrate refusal. Was:
        #   if not 30.0 <= sio2_pct <= 80.0: refuse SILICATE_WINDOW
        # Certified-band notice lives in _apply_engine_commissioning.
        # Invalid input (forbidden species, major-oxide sum) still refuses
        # here. SiO2-free melts keep the ordinary SiO2=0 basis gate from
        # the pre-table adapter (not a crash-floor refusal).
        sio2_pct = canonical_wt.get('SiO2', 0.0)
        if sio2_pct <= 0.0:
            reason = OutOfDomainReason.SILICATE_WINDOW
            reasons.append(
                f'SiO2 {sio2_pct:.3f} wt% — no silicate network '
                '(ordinary SiO2=0 basis gate)'
            )
        if major_pct <= MELTS_MAJOR_OXIDE_MIN_TOTAL_WT_PCT:
            reason = reason or OutOfDomainReason.MAJOR_SUM
            reasons.append(
                f'major oxide sum {major_pct:.3f} wt% <= '
                f'{MELTS_MAJOR_OXIDE_MIN_TOTAL_WT_PCT:g}'
            )
        if non_oxides:
            reason = OutOfDomainReason.FORBIDDEN_SPECIES
            reasons.append(
                'non-oxide species present: ' + ', '.join(sorted(non_oxides)))
        if unrecognised:
            reason = OutOfDomainReason.FORBIDDEN_SPECIES
            reasons.append(
                'unrecognised species outside MELTS basis: '
                + ', '.join(sorted(unrecognised))
            )
        if not reasons:
            return None
        return self._domain_gate_result(
            temperature_C,
            pressure_bar,
            fO2_log,
            reasons,
            diagnostics=diagnostics,
            reason=reason,
        )

    def _fe_free_absolute_fo2_crash_result(
        self,
        temperature_C: float,
        pressure_bar: float,
        fO2_log: Optional[float],
        *,
        active_components: frozenset[str],
        diagnostics: Optional[Mapping[str, object]] = None,
    ) -> EquilibriumResult:
        """Pre-launch refusal of a measured crash family, not a domain gate.

        Measured trigger (2026-08-17 harness audit): Fe-free melt AND an
        imposed absolute fO2. The subprocess transport imposes fO2=-9 when
        the request carries none, so this family dies on the binary path.
        Matching scope here is the two-component Na2O/K2O-SiO2 family that
        hits that trigger. This is not a general no-Fe predicate: Fe-free
        melts without imposed absolute fO2 can compute. A separate
        Fe-bearing sub-34 wt% SiO2 crash family is gated in
        ``engines/alphamelts/domain.py``.
        """
        message = ALPHAMELTS_BACKEND_FAILURE_MESSAGES[
            ALPHAMELTS_REASON_FE_FREE_ABSOLUTE_FO2_CRASH
        ]
        diagnostics_out = dict(diagnostics or {})
        diagnostics_out['authoritative_for_requested_conditions'] = False
        diagnostics_out['subprocess_input_guard'] = {
            'predicate': 'fe_free_and_imposed_absolute_fo2',
            'matching_scope': 'two_component_na2o_or_k2o_silica_family',
            'not_the_predicate': 'no_Fe',
            'separate_family': 'fe_bearing_sub_34_wt_pct_sio2',
            'active_components': sorted(active_components),
            'engine_version': self._engine_version or 'unknown',
        }
        diagnostics_out['backend_status_reason'] = (
            ALPHAMELTS_REASON_FE_FREE_ABSOLUTE_FO2_CRASH
        )
        _annotate_alphamelts_backend_failure(
            diagnostics_out,
            reason_code=ALPHAMELTS_REASON_FE_FREE_ABSOLUTE_FO2_CRASH,
            backend_status='not_converged',
            message=message,
        )
        return self._emit_equilibrium_result(
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            warnings=[message],
            status='not_converged',
            diagnostics=diagnostics_out,
        )

    def _subprocess_crash_family_result(
        self,
        temperature_C: float,
        pressure_bar: float,
        fO2_log: Optional[float],
        *,
        reason_code: str,
        active_components: frozenset[str],
        guard: Mapping[str, object],
        diagnostics: Optional[Mapping[str, object]] = None,
    ) -> EquilibriumResult:
        """Pre-launch engine_crash for one measured subprocess crash family.

        Status is ``not_converged`` and the category is ``engine_crash``,
        the same shape as the alkali absolute-fO2 guard. Qualification
        relabels other refusals to ``gate_refused_in_adapter`` and leaves
        ``engine_crash`` alone. ``_fe_free_absolute_fo2_crash_result``
        stays the alkali family's own builder; its diagnostic keys are a
        separate pinned contract.
        """
        message = ALPHAMELTS_BACKEND_FAILURE_MESSAGES[reason_code]
        diagnostics_out = dict(diagnostics or {})
        diagnostics_out['authoritative_for_requested_conditions'] = False
        diagnostics_out['subprocess_input_guard'] = {
            **dict(guard),
            'active_components': sorted(active_components),
            'engine_version': self._engine_version or 'unknown',
        }
        diagnostics_out['backend_status_reason'] = reason_code
        _annotate_alphamelts_backend_failure(
            diagnostics_out,
            reason_code=reason_code,
            backend_status='not_converged',
            message=message,
        )
        return self._emit_equilibrium_result(
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            warnings=[message],
            status='not_converged',
            diagnostics=diagnostics_out,
        )

    def _domain_gate_result(self, temperature_C: float, pressure_bar: float,
                            fO2_log: Optional[float],
                            reasons: List[str],
                            diagnostics: Optional[Mapping[str, object]] = None,
                            reason: OutOfDomainReason | str | None = None,
                            ) -> EquilibriumResult:
        diagnostics_out = dict(diagnostics or {})
        diagnostics_out.setdefault(
            'authoritative_for_requested_conditions',
            False,
        )
        structured_reason = reason_value(reason)
        if structured_reason is not None:
            diagnostics_out['backend_status_reason'] = structured_reason
            _annotate_alphamelts_backend_failure(
                diagnostics_out,
                reason_code=structured_reason,
                backend_status='out_of_domain',
            )
        return self._emit_equilibrium_result(
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            warnings=['DomainGate rejected: ' + '; '.join(reasons)],
            status='out_of_domain',
            diagnostics=diagnostics_out,
        )

    def _is_non_oxide_species_name(self, name: str) -> bool:
        text = str(name).strip()
        elements = re.findall(r'[A-Z][a-z]?', text)
        if not elements:
            return True
        if 'O' not in elements:
            return True
        return any(element in {'Cl', 'F', 'Br', 'I', 'S'} for element in elements)

    def _canonical_oxide_name(self, name: str) -> Optional[str]:
        key = str(name).strip()
        if key.endswith('_Liq'):
            key = key[:-4]
        return MELTS_OXIDE_ALIASES.get(key.lower())

    def _activity_diagnostic_payload(
        self,
        values: Mapping[str, object],
    ) -> tuple[dict[str, object], tuple[str, ...]]:
        oxide_activities, repair_notices = (
            _canonical_oxide_activity_map_with_notices(values)
        )
        reported: Dict[str, float] = {}
        label_map: Dict[str, dict[str, object]] = {}
        for raw_name, raw_value in dict(values or {}).items():
            label = str(raw_name)
            try:
                value = float(raw_value)
            except (TypeError, ValueError):
                continue
            if not (value > 0.0 and math.isfinite(value)):
                continue
            oxide = canonical_melt_oxide_activity_name(label)
            reported[label] = value
            label_map[label] = {
                'oxide_activity': oxide,
                'basis': (
                    'oxide_activity'
                    if oxide is not None
                    else 'reported_endmember_or_component_not_oxide_activity'
                ),
            }
        if not reported:
            return {}, repair_notices
        return (
            {
                'diagnostic_activity_basis': (
                    'reported_label; endmember/component labels are NOT '
                    'oxide activities without an explicit basis conversion'
                ),
                'diagnostic_reported_activities': reported,
                'diagnostic_oxide_activities': oxide_activities,
                'diagnostic_activity_label_map': label_map,
            },
            repair_notices,
        )

    def _normalize_composition_to_melts_basis(self, comp_wt: dict) -> dict:
        self._last_normalization_warnings = []
        normalized_basis = {oxide: 0.0 for oxide in MELTS_OXIDE_BASIS}
        feo_total = 0.0
        feo, fe2o3 = iron_oxide_values(comp_wt)
        # Premise: iron_oxide_values reads FeOt, FeOT, FeO_T, and FeO* as
        # FeO-equivalent total iron when FeO and Fe2O3 are absent. The alias
        # table also sends the spelling "feot" (FeOt and FeOT) to FeO_total,
        # and the loop below would add that same mass again.
        # Algebra: iron_oxide_values keeps the first of those keys. If this
        # loop classifies that same key as FeO_total, drop feo here. The
        # FeO_total policy below (explicit Fe3+/Fe_total ratio, redox buffer
        # with no split, or a typed refusal) then adds the mass once.
        # A real FeO/Fe2O3 split is not this case: those keys make
        # iron_oxide_values ignore the total-iron spellings, and the loop
        # skips FeO and Fe2O3, so each spelling is still counted once.
        # Unit check: feo and the FeO_total addition are both wt% of this
        # input map. Dropping the duplicated term leaves one wt% of iron.
        # Sanity: {SiO2: 80, FeOt: 10} under QFM is 10 wt% FeO before the
        # renormalisation to 100 (FeO = 100 * 10/90), not FeO 20.
        consumed_total_iron = None
        if "FeO" not in comp_wt and "Fe2O3" not in comp_wt:
            for key in _TOTAL_IRON_AS_FEO_KEYS:
                if key in comp_wt:
                    consumed_total_iron = key
                    break
        if (
            consumed_total_iron is not None
            and self._canonical_oxide_name(consumed_total_iron) == "FeO_total"
        ):
            feo = 0.0
            fe2o3 = 0.0

        for raw_name, raw_wt in comp_wt.items():
            oxide = self._canonical_oxide_name(raw_name)
            if oxide is None:
                wt = float(raw_wt)
                if wt <= 0.0:
                    continue
                self._last_normalization_warnings.append(
                    f'Dropped non-MELTS component {raw_name}')
                continue
            if oxide in ('FeO', 'Fe2O3'):
                continue
            wt = float(raw_wt)
            if wt <= 0.0:
                continue
            if oxide == 'FeO_total':
                feo_total += wt
            else:
                normalized_basis[oxide] += wt

        normalized_basis['FeO'] += feo
        normalized_basis['Fe2O3'] += fe2o3

        if feo_total > 0.0:
            if self._fe3fet_ratio is not None:
                normalized_basis['FeO'] += feo_total * (1.0 - self._fe3fet_ratio)
                normalized_basis['Fe2O3'] += (
                    feo_total * self._fe3fet_ratio / FE3_TO_FEOT_FACTOR
                )
            elif self._redox_buffer is not None:
                normalized_basis['FeO'] += feo_total
                self._last_normalization_warnings.append(
                    f'FeO_total treated as FeOt with {self._redox_buffer} '
                    'redox buffer; no FeO/Fe2O3 auto-split applied'
                )
            else:
                raise ValueError('FeO_total requires explicit redox policy')

        total = sum(normalized_basis.values())
        if total <= 0.0:
            raise ValueError('AlphaMELTS composition has no MELTS-basis oxides')
        return {
            oxide: normalized_basis[oxide] / total * 100.0
            for oxide in MELTS_OXIDE_BASIS
        }

    # ------------------------------------------------------------------
    # Python API mode (PetThermoTools)
    # ------------------------------------------------------------------

    def _equilibrate_python(
        self,
        temperature_C,
        comp_wt,
        fO2_log,
        pressure_bar,
        warnings=None,
        *,
        total_input_kg: float = 0.1,
        require_solved_fo2: bool = False,
        crash_diagnostics: Optional[Mapping[str, object]] = None,
        redox_mode: Optional[str] = None,
        gas_only_fo2_log: Optional[float] = None,
    ):
        """
        Use PetThermoTools for equilibrium calculation.

        PetThermoTools wraps alphaMELTS for Python, providing
        phase assemblage, liquid composition, and activity data.
        """
        try:
            ptt = self._require_petthermotools_runtime()
            ptt_comp = self._to_petthermotools_liq_comp(comp_wt)
            solved_pressure_bar, _pressure_policy = (
                alphamelts_effective_pressure_policy(
                    pressure_bar,
                    transport='python_api',
                )
            )
            clamp_diagnostics, result_warnings = (
                self._clamped_operating_point_context(
                    requested_temperature_C=temperature_C,
                    requested_pressure_bar=pressure_bar,
                    solved_temperature_C=temperature_C,
                    solved_pressure_bar=solved_pressure_bar,
                    transport='python_api',
                    warnings=warnings,
                )
            )
            self._melts_model_code()
            gas_only = (
                gas_only_fo2_log is not None
                and math.isfinite(float(gas_only_fo2_log))
            )
            no_fO2_constraint = (
                redox_mode == REDOX_MODE_NOT_AN_INPUT or gas_only
            )
            results = self._run_petthermotools_isolated(
                'equilibrate_MELTS',
                kwargs={
                    'Model': self._model,
                    'P_bar': solved_pressure_bar,
                    'T_C': temperature_C,
                    'comp': ptt_comp,
                    'fO2_buffer': (
                        None if no_fO2_constraint else self._redox_buffer
                    ),
                    'fO2_offset': (
                        None if no_fO2_constraint else self._fo2_offset
                    ),
                },
            )
            eq = self._parse_petthermotools_result(
                results,
                temperature_C=temperature_C,
                pressure_bar=solved_pressure_bar,
                fO2_log=None if gas_only else fO2_log,
                comp_wt=comp_wt,
                total_input_kg=total_input_kg,
                require_solved_fo2=require_solved_fo2,
                warnings=result_warnings,
                diagnostics=self._merge_diagnostics(
                    {
                        key: crash_diagnostics[key]
                        for key in (
                            'commissioning_notice',
                            'authority',
                            'certified_band',
                        )
                        if crash_diagnostics and key in crash_diagnostics
                    },
                    clamp_diagnostics,
                ),
            )
            if redox_mode == REDOX_MODE_NOT_AN_INPUT:
                return self._mark_vapor_unavailable_without_fO2(eq)
            if eq.status != 'ok':
                return eq
            vapor_fO2_log = fO2_log
            if gas_only:
                if eq.fO2_log is not None:
                    eq.diagnostics['intrinsic_fO2_log'] = eq.fO2_log
                eq.fO2_log = None
                eq.printed_fO2_echo_log = None
                eq.requested_fO2_log = float(gas_only_fo2_log)
                eq.diagnostics.update(
                    fo2_gas_only_diagnostic(float(gas_only_fo2_log))
                )
                if FO2_GAS_ONLY_NOTICE not in eq.warnings:
                    eq.warnings.append(FO2_GAS_ONLY_NOTICE)
                vapor_fO2_log = float(gas_only_fo2_log)

            # Vapor pressures via the real VapoRock helper if available,
            # fed the SOLVED equilibrium liquid composition (not the
            # pre-equilibrium input); explicit Antoine fallback otherwise.
            vaporock_envelope_diagnostics: dict[str, Any] = {}
            if self._vaporock_available:
                eq.vapor_pressures_Pa, source = (
                    self._vapor_pressures_via_vaporock_or_antoine(
                        T_C=temperature_C,
                        solved_melt_wt_pct=eq.liquid_composition_wt_pct,
                        liquid_fraction=eq.liquid_fraction,
                        fO2_log=vapor_fO2_log,
                        pressure_bar=solved_pressure_bar,
                        activities=eq.activity_coefficients,
                    )
                )
                vaporock_envelope_diagnostics = (
                    _h2_melt_envelope_diagnostics(temperature_C)
                )
            else:
                # Activity x Antoine fallback when VapoRock is unavailable.
                # Activities here are whatever _parse_petthermotools_result
                # extracted (direct tables, gamma*x, phase fields, or mu/mu0).
                # fit_target=pure_component_psat is a fit target, not a
                # first-principles evidence class; pseudo rows are backsolved
                # VapoRock curve-fit fallbacks.
                antoine_kwargs: dict[str, float] = {}
                if gas_only:
                    antoine_kwargs['pO2_bar'] = 10.0 ** float(gas_only_fo2_log)
                projection = self._activities_times_antoine_or_fail(
                    temperature_C,
                    eq.activity_coefficients,
                    comp_wt,
                    context='PetThermoTools VapoRock fallback unavailable',
                    use_melt_activity_ladder=True,
                    **antoine_kwargs,
                )
                eq.vapor_pressures_Pa, source = self._finalize_antoine_projection(
                    projection,
                    base_source='alphamelts_python_api',
                )
            eq.vapor_pressures_source = self._vapor_pressure_source_map(
                eq.vapor_pressures_Pa,
                source,
            )
            eq.diagnostics = self._vapor_pressure_diagnostics(
                {
                    **eq.diagnostics,
                    **vaporock_envelope_diagnostics,
                },
                eq.vapor_pressures_Pa,
                source,
            )

            return self._fail_closed_on_clamped_operating_point(eq)

        except EngineWorkerTimeout:
            # The worker was already killed and will respawn on the next call.
            raise
        except Exception:
            # Keep the original type. A PetThermoTools failure is already
            # origin-tagged at the library call; wrapping it as a bare
            # RuntimeError would make that tag indistinguishable from a
            # local defect.
            self._mode = None
            raise

    def _require_petthermotools_runtime(self):
        if not self._pet_payload_preloaded or self._pet_melts is None:
            raise _PetThermoToolsUnavailable(
                'PetThermoTools runtime not preloaded; call initialize() '
                'so meltsdynamic loads outside the request hot path'
            )
        if self._pet_module is None:
            raise _PetThermoToolsUnavailable(
                'PetThermoTools module not initialized'
            )
        return self._pet_module

    def _run_petthermotools_isolated(
        self,
        operation: str,
        *,
        args: tuple = (),
        kwargs: Optional[Mapping[str, object]] = None,
    ):
        """Execute a native PetThermoTools operation behind a hard deadline."""
        worker = self._pet_worker
        if worker is None:
            timeout_s = _validated_timeout_s(self._timeout_s)
            return self._run_petthermotools_cold(
                operation,
                args=args,
                kwargs=kwargs,
                timeout_s=timeout_s,
            )
        timeout_s = _validated_timeout_s(self._pet_warm_timeout_s)
        try:
            return worker.call({
                'operation': operation,
                'args': tuple(args),
                'kwargs': dict(kwargs or {}),
            }, timeout_s=timeout_s)
        except EngineWorkerTimeout:
            raise
        except TimeoutError as exc:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_TIMEOUT,
                f'PetThermoTools {operation} exceeded hard timeout of '
                f'{timeout_s:g}s',
            ) from exc
        except EngineWorkerRemoteError as exc:
            if exc.exc_name in {'ImportError', '_PetThermoToolsUnavailable'}:
                raise _PetThermoToolsUnavailable(
                    f'PetThermoTools {operation} failed: {exc.detail}\n'
                    f'{exc.remote_traceback}'
                ) from exc
            external_failure = _decode_petthermotools_remote_failure(
                exc.exc_name,
                exc.detail,
            )
            if external_failure is not None:
                raise external_failure from exc
            raise
        except RuntimeError as exc:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_SUBPROCESS_DIED,
                f'PetThermoTools {operation} worker exited without a result',
            ) from exc

    def _run_petthermotools_cold(
        self,
        operation: str,
        *,
        args: tuple,
        kwargs: Optional[Mapping[str, object]],
        timeout_s: float,
    ):
        """Retain per-call isolation until native reset earns byte parity."""
        model_code = self._melts_model_code()
        context = multiprocessing.get_context('spawn')
        parent, child = context.Pipe(duplex=True)
        process = context.Process(
            target=_run_petthermotools_worker,
            args=(
                child,
                operation,
                model_code,
                tuple(args),
                dict(kwargs or {}),
            ),
            daemon=True,
        )
        try:
            process.start()
        except Exception as exc:
            child.close()
            parent.close()
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_SUBPROCESS_DIED,
                f'PetThermoTools {operation} worker failed to start: {exc}',
            ) from exc
        child.close()
        try:
            if not parent.poll(timeout_s):
                raise _alphamelts_backend_failure_error(
                    ALPHAMELTS_REASON_TIMEOUT,
                    f'PetThermoTools {operation} exceeded hard timeout of '
                    f'{timeout_s:g}s',
                )
            try:
                message = parent.recv()
            except (EOFError, OSError) as exc:
                raise _alphamelts_backend_failure_error(
                    ALPHAMELTS_REASON_SUBPROCESS_DIED,
                    f'PetThermoTools {operation} worker exited without a result',
                ) from exc
        finally:
            parent.close()
            process.join(timeout=0.25)
            if process.is_alive():
                process.terminate()
                process.join(timeout=0.25)
            if process.is_alive():
                process.kill()
                process.join(timeout=1.0)
        if message[0] == 'ok':
            return message[1]
        _tag, exc_name, detail, child_traceback = message
        if exc_name in {'ImportError', '_PetThermoToolsUnavailable'}:
            raise _PetThermoToolsUnavailable(
                f'PetThermoTools {operation} failed: {detail}\n'
                f'{child_traceback}'
            )
        external_failure = _decode_petthermotools_remote_failure(
            exc_name,
            detail,
        )
        if external_failure is not None:
            raise external_failure
        raise EngineWorkerRemoteError(
            exc_name,
            detail,
            child_traceback,
        )

    def _to_petthermotools_liq_comp(self, comp_wt: Mapping[str, float]) -> dict:
        feo, _ = iron_oxide_values(comp_wt)
        feot = total_fe(comp_wt)
        if feot > 0.0:
            fe3fet = (feot - feo) / feot
        else:
            fe3fet = self._fe3fet_ratio or 0.0
        return {
            'SiO2_Liq': float(comp_wt.get('SiO2', 0.0)),
            'TiO2_Liq': float(comp_wt.get('TiO2', 0.0)),
            'Al2O3_Liq': float(comp_wt.get('Al2O3', 0.0)),
            'Cr2O3_Liq': float(comp_wt.get('Cr2O3', 0.0)),
            'FeOt_Liq': feot,
            'MnO_Liq': float(comp_wt.get('MnO', 0.0)),
            'MgO_Liq': float(comp_wt.get('MgO', 0.0)),
            'CaO_Liq': float(comp_wt.get('CaO', 0.0)),
            'Na2O_Liq': float(comp_wt.get('Na2O', 0.0)),
            'K2O_Liq': float(comp_wt.get('K2O', 0.0)),
            'P2O5_Liq': float(comp_wt.get('P2O5', 0.0)),
            'H2O_Liq': 0.0,
            'CO2_Liq': 0.0,
            'Fe3Fet_Liq': max(0.0, min(1.0, fe3fet)),
        }

    def _composition_for_liquidus_finder(
        self,
        *,
        composition_kg: Optional[Dict[str, float]],
        composition_mol: Optional[Dict[str, float]],
        composition_mol_by_account: Optional[Mapping[str, Mapping[str, float]]],
        species_formula_registry: Optional[Mapping[str, object]],
        pressure_bar: float,
        fO2_log: float,
        min_T_C: float,
        repair_notices: Optional[List[str]] = None,
    ) -> dict | LiquidusSolidusResult:
        if repair_notices is None:
            repair_notices = []
        if composition_mol_by_account is not None:
            unsupported = self._unsupported_accounts(composition_mol_by_account)
            if unsupported:
                diagnostics = self._out_of_domain_diagnostics(
                    temperature_C=min_T_C,
                    pressure_bar=pressure_bar,
                    fO2_log=fO2_log,
                    composition_wt_pct=None,
                    composition_mol=composition_mol,
                    composition_mol_by_account=composition_mol_by_account,
                    repair_notices=repair_notices,
                )
                return LiquidusSolidusResult(
                    status='out_of_domain',
                    warnings=(
                        'unsupported ledger accounts present: '
                        + ', '.join(
                            f'{account}={species}'
                            for account, species in sorted(unsupported.items())
                        ),
                        *repair_notices,
                    ),
                    diagnostics=diagnostics,
                )
            composition_mol = {}
            for species, mol in composition_mol_by_account.get(
                'process.cleaned_melt', {}
            ).items():
                composition_mol[species] = (
                    composition_mol.get(species, 0.0) + float(mol))
        if composition_mol is not None:
            composition_kg = {
                species: float(mol)
                * resolve_species_formula(
                    species,
                    species_formula_registry,
                ).molar_mass_kg_per_mol()
                for species, mol in composition_mol.items()
                if float(mol) > 0.0
            }
        else:
            composition_kg = dict(composition_kg or {})

        raw_comp_wt = self._composition_kg_to_wt_pct(composition_kg)
        diagnostics = self._out_of_domain_diagnostics(
            temperature_C=min_T_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            composition_wt_pct=raw_comp_wt,
            composition_mol=composition_mol,
            composition_mol_by_account=composition_mol_by_account,
            repair_notices=repair_notices,
        )
        if not raw_comp_wt:
            return LiquidusSolidusResult(
                status='out_of_domain',
                warnings=(
                    'AlphaMELTS liquidus finder received no melt oxides',
                    *repair_notices,
                ),
                diagnostics=diagnostics,
            )
        domain_rejection = self._domain_gate(
            raw_comp_wt,
            temperature_C=min_T_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            diagnostics=diagnostics,
        )
        if domain_rejection is not None:
            return LiquidusSolidusResult(
                status='out_of_domain',
                warnings=tuple(dict.fromkeys((
                    *domain_rejection.warnings,
                    *repair_notices,
                ))),
                diagnostics=dict(domain_rejection.diagnostics),
            )
        self._apply_engine_commissioning(
            raw_comp_wt,
            temperature_C=min_T_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            diagnostics=diagnostics,
        )
        try:
            return self._normalize_composition_to_melts_basis(raw_comp_wt)
        except ValueError as exc:
            return LiquidusSolidusResult(
                status='out_of_domain',
                warnings=(
                    f'AlphaMELTS composition rejected: {exc}',
                    *repair_notices,
                ),
                diagnostics=diagnostics,
            )

    def _find_petthermotools_liquidus_C(
        self,
        comp_wt: Mapping[str, float],
        *,
        pressure_bar: float,
        seed_T_C: float,
    ) -> tuple[Optional[float], tuple[str, ...]]:
        from engines.alphamelts.thermoengine import (
            DECLARED_THERMOENGINE_FAILURE_TYPES,
        )

        try:
            ptt = self._require_petthermotools_runtime()
        except ImportError as exc:
            return None, (f'PetThermoTools runtime unavailable: {exc}',)
        ptt_comp = self._to_petthermotools_liq_comp(comp_wt)
        find_liq_melts = getattr(ptt, 'findLiq_MELTS', None)
        find_liq = getattr(ptt, 'findLiq', None)
        self._melts_model_code()
        evaluation_pressure_bar, _pressure_policy = (
            alphamelts_effective_pressure_policy(
                pressure_bar,
                transport='python_api',
            )
        )
        if callable(find_liq_melts):
            operation = 'findLiq_MELTS'
            args = ()
            kwargs = {
                'P_bar': evaluation_pressure_bar,
                'Model': self._model,
                'T_C_init': float(seed_T_C),
                'comp': ptt_comp,
                'fO2_buffer': self._redox_buffer,
                'fO2_offset': self._fo2_offset,
                'Step': 50.0,
            }
        elif callable(find_liq):
            operation = 'findLiq'
            args = (None, 0)
            kwargs = {
                'Model': self._model,
                'P_bar': evaluation_pressure_bar,
                'T_initial_C': float(seed_T_C),
                'comp': ptt_comp,
                'fO2_buffer': self._redox_buffer,
                'fO2_offset': self._fo2_offset,
            }
        else:
            return None, ('PetThermoTools findLiq API not found',)
        try:
            raw = self._run_petthermotools_isolated(
                operation,
                args=args,
                kwargs=kwargs,
            )
        except (
            AlphaMELTSConfigurationError,
            AlphaMELTSSubprocessContractError,
        ):
            self._mode = None
            raise
        except EngineWorkerTimeout as exc:
            return None, (
                f'PetThermoTools findLiq failed '
                f'({type(exc).__name__}): {exc}',
            )
        except ImportError as exc:
            return None, (
                f'PetThermoTools findLiq unavailable '
                f'({type(exc).__name__}): {exc}',
            )
        except DECLARED_THERMOENGINE_FAILURE_TYPES as exc:
            origin = getattr(exc, 'exception_class', type(exc).__name__)
            detail = getattr(exc, 'message', str(exc))
            return None, (
                f'PetThermoTools findLiq failed ({origin}): {detail}',
            )
        return self._extract_temperature_C(raw), ()

    def _extract_temperature_C(self, raw: Any) -> Optional[float]:
        if raw is None:
            return None
        if self._is_number(raw):
            return float(raw)
        if isinstance(raw, Mapping):
            for key in (
                'T_Liq',
                'T_liq',
                'T_liquidus_C',
                'liquidus_T_C',
                'Liquidus',
                'liquidus',
                'T_C',
                'T',
            ):
                if key in raw and self._is_number(raw[key]):
                    return float(raw[key])
            for value in raw.values():
                found = self._extract_temperature_C(value)
                if found is not None:
                    return found
        if isinstance(raw, (tuple, list)):
            for value in raw:
                found = self._extract_temperature_C(value)
                if found is not None:
                    return found
        for key in (
            'T_Liq',
            'T_liq',
            'T_liquidus_C',
            'liquidus_T_C',
            'Liquidus',
            'liquidus',
            'T_C',
            'T',
        ):
            value = getattr(raw, key, None)
            if value is not None and self._is_number(value):
                return float(value)
        return None

    # ------------------------------------------------------------------
    # Subprocess mode
    # ------------------------------------------------------------------

    def _equilibrate_subprocess(
        self,
        temperature_C,
        comp_wt,
        fO2_log,
        pressure_bar,
        warnings=None,
        *,
        total_input_kg: float,
        diagnostics: Optional[Mapping[str, object]] = None,
        redox_mode: Optional[str] = None,
        run_mode: AlphaMELTSSubprocessRunMode,
        gas_only_fo2_log: Optional[float] = None,
    ):
        """
        Run alphaMELTS binary via subprocess.

        Writes a .melts input file, runs the binary, and parses
        the *_tbl.txt output files for phase data.

        Slower (~1-3s per call) but reliable.
        """
        if not self._subprocess_calc_mode_configured:
            self._configure_subprocess_calc_mode(
                _ambient_calc_mode()
            )
        if self._subprocess_model_error is not None:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_MODEL_UNVERIFIED,
                self._subprocess_model_error,
            )
        if self._subprocess_calc_mode_conflict:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_CALC_MODE_MISMATCH,
                'ambient='
                f'{self._effective_subprocess_calc_mode!r}; '
                f'resolved={self._model_calc_mode!r}',
            )
        calc_mode = self._effective_subprocess_calc_mode
        if calc_mode is None:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_MODEL_UNVERIFIED,
                f'AlphaMELTS model {self._model!r} has no resolved calculation mode',
            )

        requested_temperature_C = float(temperature_C)
        requested_pressure_bar = float(pressure_bar)
        if requested_pressure_bar < ALPHAMELTS_SUBPROCESS_MIN_PRESSURE_BAR:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_PRESSURE_UNSUPPORTED,
                f'requested={requested_pressure_bar:g} bar; '
                f'minimum={ALPHAMELTS_SUBPROCESS_MIN_PRESSURE_BAR:g} bar',
            )
        # t-894: the published 800 C / 1073.15 K floor is a commissioning
        # band, not a pre-equilibrate refusal. Was:
        #   if requested_temperature_C < ALPHAMELTS_SUBPROCESS_MIN_TEMPERATURE_C:
        #       return _domain_gate_result(... TEMPERATURE_UNSUPPORTED)
        # Certified-band T is notice+run (see _apply_engine_commissioning).
        # Crashes from the subprocess remain typed engine_crash.
        active_components = frozenset(
            str(oxide)
            for oxide, wt_pct in comp_wt.items()
            if float(wt_pct) > ALPHAMELTS_MIN_EMITTED_COMPONENT_WT_PCT
        )
        alkali_silica_binaries = (
            frozenset({'SiO2', 'Na2O'}),
            frozenset({'SiO2', 'K2O'}),
        )
        gas_only = (
            gas_only_fo2_log is not None
            and math.isfinite(float(gas_only_fo2_log))
        )
        if (
            (
                redox_mode == REDOX_MODE_NOT_AN_INPUT
                or gas_only
            )
            and active_components in alkali_silica_binaries
        ):
            assessment_diagnostics = dict(diagnostics or {})
            sio2_wt_pct = self._canonical_sio2_wt_pct(comp_wt)
            if (
                assessment_diagnostics.get('below_crash_floor') is True
                and assessment_diagnostics.get(
                    'sio2_crash_floor_wt_pct'
                ) is not None
            ):
                crash_floor = float(
                    assessment_diagnostics['sio2_crash_floor_wt_pct']
                )
                return self._domain_gate_result(
                    requested_temperature_C,
                    requested_pressure_bar,
                    fO2_log,
                    [
                        'redox-free Na2O/K2O-SiO2 composition has '
                        f'SiO2 {sio2_wt_pct:.3f} wt% below the observed '
                        f'alphaMELTS crash floor of {float(crash_floor):g} wt%'
                    ],
                    diagnostics={
                        **dict(diagnostics or {}),
                        'redox_mode': redox_mode,
                        'sio2_crash_floor_wt_pct': float(crash_floor),
                        'sio2_wt_pct': sio2_wt_pct,
                    },
                    reason=OutOfDomainReason.SILICATE_WINDOW,
                )
        if (
            not gas_only
            and redox_mode != REDOX_MODE_NOT_AN_INPUT
            and fO2_log is not None
            and active_components in alkali_silica_binaries
        ):
            return self._fe_free_absolute_fo2_crash_result(
                requested_temperature_C,
                requested_pressure_bar,
                fO2_log,
                active_components=active_components,
                diagnostics=diagnostics,
            )
        # Resolver owns fO2 validity. The crash guards below see its result.
        fO2_path, fO2_offset = self._subprocess_fo2_constraint(
            fO2_log,
            redox_mode=redox_mode,
        )
        if active_components == _CAO_SIO2_BINARY:
            return self._subprocess_crash_family_result(
                requested_temperature_C,
                requested_pressure_bar,
                fO2_log,
                reason_code=ALPHAMELTS_REASON_CAO_SIO2_BINARY_CRASH,
                active_components=active_components,
                guard={
                    'predicate': 'two_component_cao_sio2',
                    'matching_scope': 'cao_sio2_binary',
                    'independent_of_imposed_fo2': True,
                    'measured_signal': 'SIGABRT',
                    'not_the_predicate': 'no_Fe',
                    'resolved_fo2_path': fO2_path,
                    'resolved_fo2_offset': fO2_offset,
                },
                diagnostics=diagnostics,
            )
        if gas_only:
            # The melt has no redox couple. Omit the fO2 path so the binary
            # equilibrates the stated bulk, and keep the printed absolute for
            # the gas projection after the parse. Named buffers are not
            # rewritten here: they still hit the crash guards above.
            fO2_path, fO2_offset = None, None
        if (
            fO2_path is not None
            and active_components in (
                _FE_FREE_SILICATE_IMPOSED_FO2_CRASH_FAMILIES
            )
        ):
            return self._subprocess_crash_family_result(
                requested_temperature_C,
                requested_pressure_bar,
                fO2_log,
                reason_code=(
                    ALPHAMELTS_REASON_FE_FREE_SILICATE_IMPOSED_FO2_CRASH
                ),
                active_components=active_components,
                guard={
                    'predicate': 'fe_free_silicate_and_imposed_fo2',
                    'matching_scope': (
                        'al2o3_cao_sio2_al2o3_sio2_cao_na2o_sio2'
                    ),
                    'component_sets': [
                        sorted(components)
                        for components in (
                            _FE_FREE_SILICATE_IMPOSED_FO2_CRASH_FAMILIES
                        )
                    ],
                    'measured_signal': 'SIGSEGV',
                    'not_the_predicate': 'no_Fe',
                    'separate_family': (
                        ALPHAMELTS_REASON_FE_FREE_ABSOLUTE_FO2_CRASH
                    ),
                    'resolved_fo2_path': fO2_path,
                    'resolved_fo2_offset': fO2_offset,
                },
                diagnostics=diagnostics,
            )
        with tempfile.TemporaryDirectory() as tmpdir:
            # Write .melts file
            melts_path = Path(tmpdir) / 'input.melts'
            # Single contract T for this channel: binary32-quantize once, then
            # write / env / isothermal guard / result diagnostics all use that
            # value. Cache keys that name this equilibrium must use the same
            # binary32 determinant (keyed T == executed-contract T); do not
            # re-quantize elsewhere.
            calculation_temperature_C = serialize_melts_file_temperature_C(
                requested_temperature_C
            )
            if run_mode is AlphaMELTSSubprocessRunMode.LIQUIDUS_FINDER:
                calculation_temperature_C = serialize_melts_file_temperature_C(
                    max(
                        calculation_temperature_C,
                        ALPHAMELTS_LIQUIDUS_SEED_TEMPERATURE_C,
                    )
                )
            calculation_pressure_bar, _pressure_policy = (
                alphamelts_effective_pressure_policy(
                    requested_pressure_bar,
                    transport='subprocess',
                )
            )
            result_warnings = list(warnings or [])
            self._write_melts_file(
                melts_path,
                comp_wt,
                calculation_temperature_C,
                calculation_pressure_bar,
                fO2_path=fO2_path,
                fO2_offset=fO2_offset,
            )

            binary = self._binary_path or self._engine_path
            if binary is None:
                raise _alphamelts_backend_failure_error(
                    ALPHAMELTS_REASON_MISSING_BINARY,
                    'subprocess binary is not configured',
                )
            starting_guess = (
                '1'
                if run_mode is AlphaMELTSSubprocessRunMode.ISOTHERMAL
                else '2'
            )
            # Menu option 4 with a one-step bound is required by alphaMELTS 2
            # to emit System_main_tbl.txt.  That file is the engine-owned
            # source for fO2, liquid density, and liquid viscosity.
            menu_input = f'1\ninput.melts\n4\n{starting_guess}\n1\nx\n'
            env = os.environ.copy()
            env['ALPHAMELTS_CALC_MODE'] = calc_mode
            env['ALPHAMELTS_RUN_MODE'] = 'isobaric'
            env['ALPHAMELTS_DELTAT'] = '0'
            # Same contract value as the .melts file (not a second quantization).
            _t_fmt = f'.{ALPHAMELTS_MELTS_FILE_TEMPERATURE_DECIMALS}f'
            env['ALPHAMELTS_MINT'] = format(calculation_temperature_C, _t_fmt)
            env['ALPHAMELTS_MAXT'] = format(calculation_temperature_C, _t_fmt)
            env['ALPHAMELTS_CELSIUS_OUTPUT'] = 'true'

            # Run alphaMELTS directly. The alphaMELTS 2 app runner only
            # emits *_tbl.txt for path-style runs; single-point equilibria
            # report the stable phase assemblage on stdout. This one-point
            # API is not the freeze-gate cooling path.
            timeout_s = _validated_timeout_s(getattr(
                self,
                '_timeout_s',
                ALPHAMELTS_DEFAULT_TIMEOUT_S,
            ))
            try:
                result = _run_alphamelts_subprocess(
                    [str(binary), '1'],
                    cwd=tmpdir,
                    input=menu_input,
                    capture_output=True, text=True,
                    timeout=timeout_s,
                    env=env,
                )
            except subprocess.TimeoutExpired as exc:
                process_group_killed = bool(getattr(
                    exc,
                    'process_group_killed',
                    False,
                ))
                launcher_reaped = bool(getattr(
                    exc,
                    'launcher_reaped',
                    False,
                ))
                descendant_containment = getattr(
                    exc,
                    'descendant_containment',
                    ALPHAMELTS_DESCENDANT_CONTAINMENT,
                )
                cleanup_detail = '; '.join((
                    (
                        'process group SIGKILLed'
                        if process_group_killed
                        else 'process-group kill not confirmed'
                    ),
                    (
                        'launcher reaped'
                        if launcher_reaped
                        else 'launcher reap not confirmed'
                    ),
                ))
                return self._subprocess_operational_failure_result(
                    temperature_C=requested_temperature_C,
                    pressure_bar=requested_pressure_bar,
                    fO2_log=fO2_log,
                    warnings=result_warnings,
                    diagnostics=diagnostics,
                    reason_code=ALPHAMELTS_REASON_TIMEOUT,
                    failure={
                        'stage': 'alphamelts_subprocess_execute',
                        'command': [str(binary), '1'],
                        'timeout_s': timeout_s,
                        'pid': getattr(exc, 'pid', None),
                        'process_group_killed': process_group_killed,
                        'launcher_reaped': launcher_reaped,
                        'descendant_containment': descendant_containment,
                    },
                    detail=(
                        f'exceeded {timeout_s:g}s; {cleanup_detail}'
                    ),
                )
            except FileNotFoundError as exc:
                self._mode = None
                raise _alphamelts_backend_failure_error(
                    ALPHAMELTS_REASON_MISSING_BINARY,
                    f'binary not found: {exc}',
                ) from exc

            if result.returncode < 0:
                signal_name = _signal_name(result.returncode)
                failure = {
                    'stage': 'alphamelts_subprocess_execute',
                    'command': [str(binary), '1'],
                    'returncode': result.returncode,
                    'signal': signal_name,
                }
                # PetThermoTools worker deaths (warm exit, cold start, cold
                # EOF) stay unchanged: those paths have no .melts input
                # and no alphaMELTS stderr. They raise, they do not return
                # this result.
                failure.update(_subprocess_died_diagnostics(
                    melts_path,
                    result.stderr,
                ))
                # These five native fault signals are deterministic for the
                # input. SIGKILL, SIGTERM, SIGHUP, SIGINT, SIGPROF, and every
                # other signal are external exits, not engine convergence.
                # The category of both reasons is engine_crash, so the
                # score cell's refusal_reason stays engine_crash.
                reason_code = (
                    ALPHAMELTS_REASON_SUBPROCESS_DIED
                    if signal_is_binary_fault(signal_name)
                    else ALPHAMELTS_REASON_EXIT_SIGNAL
                )
                return self._subprocess_operational_failure_result(
                    temperature_C=requested_temperature_C,
                    pressure_bar=requested_pressure_bar,
                    fO2_log=fO2_log,
                    warnings=result_warnings,
                    diagnostics=diagnostics,
                    reason_code=reason_code,
                    failure=failure,
                    detail=f'{signal_name} (returncode {result.returncode})',
                )
            if result.returncode > 0:
                raise _alphamelts_backend_failure_error(
                    ALPHAMELTS_REASON_NONZERO_EXIT,
                    f'returncode {result.returncode}: '
                    f'{result.stderr or result.stdout}',
                )

            table_outputs = {}
            for table_name in (
                'System_main_tbl.txt',
                'Phase_main_tbl.txt',
                'Solid_comp_tbl.txt',
                'Bulk_comp_tbl.txt',
                'Liquid_comp_tbl.txt',
            ):
                table_path = Path(tmpdir) / table_name
                table_outputs[table_name] = (
                    table_path.read_text(errors='replace')
                    if table_path.is_file()
                    else ''
                )
            eq = self._parse_single_point_stdout(
                f'{result.stdout}\n{result.stderr}',
                # Guard compares executed vs the as-serialized contract T
                # (channel precision + float32 residual), not the raw caller
                # float before serialization.
                requested_temperature_C=calculation_temperature_C,
                pressure_bar=calculation_pressure_bar,
                fO2_log=fO2_log,
                total_input_kg=total_input_kg,
                warnings=result_warnings,
                diagnostics=diagnostics,
                success_diagnostics=diagnostics,
                run_mode=run_mode,
                system_output=table_outputs['System_main_tbl.txt'],
                fO2_constraint={
                    'path': fO2_path,
                    'offset': fO2_offset,
                },
                redox_mode=redox_mode,
                table_outputs=table_outputs,
                gas_only_fo2_log=(
                    float(gas_only_fo2_log) if gas_only else None
                ),
            )
            if redox_mode == REDOX_MODE_NOT_AN_INPUT:
                return self._mark_vapor_unavailable_without_fO2(eq)
            if eq.status != 'ok':
                return eq
            (
                eq.vapor_pressures_Pa,
                eq.vapor_pressures_source,
                vapor_diagnostics,
            ) = self._builtin_vapor_projection_for_subprocess(eq)
            # Evaporation reads vapor_pressure_zero_reason on the equilibrium
            # diagnostic, not under subprocess_vapor_projection. Hoist only a
            # notice the projection already typed (reason, authority, band).
            vapor_fields: dict[str, object] = {
                'subprocess_vapor_projection': vapor_diagnostics,
            }
            authority_notice = vapor_diagnostics.get(
                'vapor_pressure_authority_notice'
            )
            zero_reason = vapor_diagnostics.get('vapor_pressure_zero_reason')
            if (
                isinstance(authority_notice, Mapping)
                and isinstance(zero_reason, str)
                and zero_reason
            ):
                vapor_fields['vapor_pressure_zero_reason'] = zero_reason
                vapor_fields['vapor_pressure_authority_notice'] = dict(
                    authority_notice
                )
            eq.diagnostics = self._merge_diagnostics(
                eq.diagnostics,
                vapor_fields,
            )
            return eq

    def _subprocess_operational_failure_result(
        self,
        *,
        temperature_C: float,
        pressure_bar: float,
        fO2_log: Optional[float],
        warnings: List[str],
        diagnostics: Optional[Mapping[str, object]],
        reason_code: str,
        failure: Mapping[str, object],
        detail: str,
    ) -> EquilibriumResult:
        message = _alphamelts_backend_failure_detail(reason_code, detail)
        failure_diagnostics = self._diagnostics_with_backend_status_reason(
            diagnostics,
            backend_status='out_of_domain',
            reason=reason_code,
            message=message,
        )
        crash_point = dict(
            failure_diagnostics.get('out_of_domain_crash_point', {}) or {}
        )
        crash_point['stage'] = 'alphamelts_subprocess_execute'
        failure_diagnostics['out_of_domain_crash_point'] = crash_point
        failure_diagnostics['subprocess_failure'] = dict(failure)
        if (
            reason_code == ALPHAMELTS_REASON_SUBPROCESS_DIED
            and failure_diagnostics.get('below_crash_floor') is True
        ):
            failure_diagnostics['engine_reason'] = (
                'sio2_below_observed_crash_floor'
            )
        return self._emit_equilibrium_result(
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            warnings=[*warnings, message],
            status='out_of_domain',
            diagnostics=failure_diagnostics,
        )

    def _subprocess_fo2_constraint(
        self,
        fO2_log: Optional[float],
        *,
        redox_mode: Optional[str] = None,
    ) -> tuple[str | None, float | None]:
        # equilibrate owns mode and fO2 validation for every transport; this
        # helper only translates the accepted request into MELTS-file fields.
        if redox_mode == REDOX_MODE_NOT_AN_INPUT:
            return None, None
        if self._redox_buffer is not None:
            path = 'FMQ' if self._redox_buffer == 'QFM' else self._redox_buffer
            return path, float(self._fo2_offset or 0.0)
        if self._fo2_offset is not None:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_FO2_CONSTRAINT_INVALID,
                'fO2_offset requires fO2_buffer',
            )
        value = float(fO2_log)
        if not math.isfinite(value):
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_FO2_CONSTRAINT_INVALID,
                f'absolute fO2_log={fO2_log!r}',
            )
        return 'Absolute', value

    def _write_melts_file(self, path: Path, comp_wt: dict,
                           T_C: float, P_bar: float, *,
                           fO2_path: str | None,
                           fO2_offset: float | None):
        """Write a .melts input file for alphaMELTS.

        Temperature is quantized to the binary32 determinant
        (``serialize_melts_file_temperature_C``) and emitted at
        ``ALPHAMELTS_MELTS_FILE_TEMPERATURE_DECIMALS``. Callers that own the
        isothermal contract must pass the already-quantized contract T so
        write / guard / cache key share one value; this helper re-serializes
        idempotently as a safety net.
        """
        lines = ['Title: regolith_pyrolysis_simulator']
        for oxide, wt in sorted(comp_wt.items()):
            if wt > ALPHAMELTS_MIN_EMITTED_COMPONENT_WT_PCT:
                # Map our oxide names to MELTS format
                melts_name = oxide.replace('2O3', '2O3').replace('2O', '2O')
                lines.append(f'Initial Composition: {melts_name} {wt:.4f}')
        contract_T_C = serialize_melts_file_temperature_C(T_C)
        lines.append(
            f'Initial Temperature: '
            f'{contract_T_C:.{ALPHAMELTS_MELTS_FILE_TEMPERATURE_DECIMALS}f}'
        )
        lines.append(f'Initial Pressure: {P_bar:.6g}')
        if (fO2_path is None) != (fO2_offset is None):
            raise ValueError('fO2 path and offset must both be present or absent')
        if fO2_path is not None and fO2_offset is not None:
            lines.append(f'Log fO2 Path: {fO2_path}')
            lines.append(
                f'Log fO2 Offset: {_format_melts_file_fO2_offset(fO2_offset)}'
            )

        with open(path, 'w') as f:
            f.write('\n'.join(lines) + '\n')

    def _parse_liquidus_C(self, output: str) -> Optional[float]:
        match = re.search(
            r'Found the liquidus at T\s*=\s*([0-9.+\-Ee]+)\s*\(C\)',
            output,
        )
        if match is None:
            return None
        return _float_engine_numeric_token(
            match.group(1),
            context='liquidus_C',
        )

    def _parse_executed_temperatures_C(self, output: str) -> list[float]:
        matches = re.finditer(
            r'Initial alphaMELTS calculation at:.*?\bT\s+'
            r'(?P<started>[0-9.+\-Ee]+)\s*\(C\)'
            r'|Initial calculation failed\s*\(\s*'
            r'(?P<failed_pressure>[0-9.+\-Ee]+)\s+bars\s*,\s*'
            r'(?P<failed>[0-9.+\-Ee]+)\s+C\s*\)!',
            output,
        )
        temperatures = []
        for match in matches:
            started = match.group('started')
            if started is not None:
                temperatures.append(
                    _float_engine_numeric_token(
                        started,
                        context='executed temperature_C',
                    )
                )
                continue
            pressure_bar = _float_engine_numeric_token(
                match.group('failed_pressure'),
                context='failed-calculation pressure',
            )
            failed_temperature_C = _float_engine_numeric_token(
                match.group('failed'),
                context='failed-calculation temperature_C',
            )
            # alphaMELTS 2.3.1 emits its internal reset state as 0 bar, 0 K.
            # -273.15 C is therefore not an executed thermodynamic state.
            if pressure_bar == 0.0 and failed_temperature_C == -273.15:
                continue
            temperatures.append(failed_temperature_C)
        return temperatures

    def _parse_system_main_output(self, output: str) -> dict[str, object]:
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        for index, line in enumerate(lines):
            headers = line.split()
            if (
                'Temperature' not in headers
                or not any(name.startswith('fO2(') for name in headers)
            ):
                continue
            if index + 1 >= len(lines):
                raise ValueError('System_main_tbl.txt lacks data row')
            values = lines[index + 1].split()
            if len(values) != len(headers):
                raise ValueError(
                    'System_main_tbl.txt row width '
                    f'{len(values)} != header width {len(headers)}'
                )

            def number(name: str) -> float:
                return float(values[headers.index(name)])

            non_finite_columns: list[str] = []

            def optional_number(name: str) -> Optional[float]:
                if name not in headers:
                    return None
                raw_value = values[headers.index(name)]
                if raw_value.lower() == 'n/a':
                    return None
                try:
                    value = float(raw_value)
                except ValueError as exc:
                    raise ValueError(
                        f'System_main_tbl.txt invalid {name}={raw_value!r}'
                    ) from exc
                # nan/inf is not a property value. Omit it. Required columns
                # (system mass, absolute fO2) still fail closed when the
                # omitted value leaves them absent. A non-numeric token still
                # raises: that row is not this typed omission.
                return self._omit_nonfinite_engine_number(
                    value, name, non_finite_columns
                )

            fO2_index = next(
                (
                    i for i, name in enumerate(headers)
                    if name.lower().startswith('fo2(absolute)')
                ),
                None,
            )
            payload: dict[str, object] = {}
            density_g_cm3 = optional_number('rhol')
            if density_g_cm3 is not None and density_g_cm3 > 0.0:
                payload['liquid_density_kg_m3'] = density_g_cm3 * 1000.0
            log10_viscosity_poise = optional_number('viscosity')
            if log10_viscosity_poise is not None:
                payload['liquid_viscosity_Pa_s'] = (
                    0.1 * (10.0 ** log10_viscosity_poise)
                )
            if fO2_index is not None:
                payload['fO2_header'] = headers[fO2_index]
                fO2_value = optional_number(headers[fO2_index])
                if fO2_value is not None:
                    payload['fO2_value'] = fO2_value
            if 'Temperature' in headers:
                payload['temperature_C'] = number('Temperature')
            system_mass_g = optional_number('mass')
            if system_mass_g is not None and system_mass_g > 0.0:
                payload['system_mass_g'] = system_mass_g
            for header, field in (
                ('H', 'system_enthalpy'),
                ('S', 'system_entropy'),
                ('V', 'system_volume'),
                ('Cp', 'system_heat_capacity_Cp'),
                ('dVdP*10^6', 'system_dVdP'),
                ('dVdT*10^6', 'system_dVdT'),
                ('phi', 'system_phi'),
                ('chisqr', 'system_chisqr'),
            ):
                if header in headers:
                    payload[field] = optional_number(header)
            delta_qfm_header = next(
                (
                    name for name in headers
                    if name.lower() in {'fo2-(qfm)', 'fo2-(fmq)'}
                ),
                None,
            )
            if delta_qfm_header is not None:
                payload['system_fO2_delta_QFM'] = optional_number(
                    delta_qfm_header
                )
            solid_density_g_cm3 = optional_number('rhos')
            payload['system_solid_density_rhos'] = (
                solid_density_g_cm3 * 1000.0
                if solid_density_g_cm3 is not None
                and solid_density_g_cm3 > 0.0
                else None
            )
            if non_finite_columns:
                payload['non_finite_system_columns'] = tuple(
                    non_finite_columns
                )
            return payload
        return {}

    @staticmethod
    def _omit_nonfinite_engine_number(
        value: float,
        label: str,
        omitted: list[str],
    ) -> Optional[float]:
        """Omit nan/inf. Record ``label`` once. Never substitute 0."""
        if math.isfinite(value):
            return value
        if label not in omitted:
            omitted.append(label)
        return None

    def _parse_phase_main_output(self, output: str) -> dict[str, object]:
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        header_index = next(
            (
                index for index, line in enumerate(lines)
                if line.startswith('index ')
                and ' Pressure ' in f' {line} '
                and ' Temperature ' in f' {line} '
            ),
            None,
        )
        if header_index is None:
            if lines:
                raise ValueError('Phase_main_tbl.txt lacks parseable header')
            return {}
        headers = lines[header_index].split()
        try:
            oxide_start = headers.index('Temperature') + 2
        except ValueError as exc:
            raise ValueError('Phase_main_tbl.txt malformed header') from exc
        oxides = headers[oxide_start:]
        if not oxides:
            raise ValueError('Phase_main_tbl.txt lacks oxide columns')

        accumulated: dict[str, dict[str, object]] = {}
        phase_instances: list[dict[str, object]] = []
        omitted_phase_columns: list[str] = []
        thermo_fields = (
            ('enthalpy', 'enthalpy_J'),
            ('entropy', 'entropy_J_K'),
            ('volume', 'volume_m3'),
            ('heat_capacity_Cp', 'heat_capacity_J_K'),
        )
        for line in lines[header_index + 1:]:
            tokens = line.split()
            if len(tokens) < 7 + len(oxides):
                raise ValueError(
                    f'Phase_main_tbl.txt malformed row: {line!r}'
                )
            instance_id = tokens[0]
            phase = re.sub(r'\d+$', '', instance_id)
            try:
                mass_g = float(tokens[1])
                raw_thermo = [float(value) for value in tokens[2:6]]
                composition_values = [
                    float(value) for value in tokens[-len(oxides):]
                ]
            except ValueError as exc:
                raise ValueError(
                    f'Phase_main_tbl.txt has non-numeric table value: {line!r}'
                ) from exc
            # Mass is the phase amount, same as system mass: a non-finite
            # token is not an optional thermo cell.
            if not math.isfinite(mass_g):
                raise ValueError(
                    f'Phase_main_tbl.txt non-finite mass: {line!r}'
                )
            thermo_values: dict[str, Optional[float]] = {}
            for (key, published), raw_value in zip(thermo_fields, raw_thermo):
                thermo_values[key] = self._omit_nonfinite_engine_number(
                    raw_value,
                    f'{phase}.{published}',
                    omitted_phase_columns,
                )
            property_tokens = tokens[6:-len(oxides)]
            if not property_tokens:
                raise ValueError(
                    f'Phase_main_tbl.txt lacks density/formula field: {line!r}'
                )
            # AlphaMELTS prints liquid viscosity or a solid formula in this
            # slot, despite older table descriptions calling it density.
            # The table's mass (g) / volume (cm3) is the phase density.
            volume = thermo_values['volume']
            density_kg_m3 = (
                mass_g / volume * 1000.0
                if (
                    mass_g > 0.0
                    and volume is not None
                    and volume > 0.0
                )
                else None
            )
            phase_instances.append({
                'instance_id': instance_id,
                'phase': phase,
                'solver_basis_mass_kg': mass_g / 1000.0,
                'formula_or_endmember_token': ' '.join(property_tokens),
                'enthalpy_J': thermo_values['enthalpy'],
                'entropy_J_K': thermo_values['entropy'],
                'volume_m3': (
                    None if volume is None else volume * 1.0e-6
                ),
                'heat_capacity_J_K': thermo_values['heat_capacity_Cp'],
                'density_kg_m3': density_kg_m3,
                'reference_mass_kg': mass_g / 1000.0,
                'reference_basis': 'alphamelts_solver_phase_amount',
                'composition_wt_pct': dict(zip(oxides, composition_values)),
            })

            entry = accumulated.setdefault(
                phase,
                {
                    'mass_g': 0.0,
                    'enthalpy': None,
                    'entropy': None,
                    'volume': None,
                    'heat_capacity_Cp': None,
                    'density_mass_sum': 0.0,
                    'density_mass_g': 0.0,
                    'composition_mass_sums': {oxide: 0.0 for oxide in oxides},
                },
            )
            entry['mass_g'] = float(entry['mass_g']) + mass_g
            for key, value in thermo_values.items():
                if value is None:
                    continue
                current = entry[key]
                entry[key] = (
                    value if current is None else float(current) + value
                )
            if density_kg_m3 is not None and mass_g > 0.0:
                entry['density_mass_sum'] = (
                    float(entry['density_mass_sum']) + density_kg_m3 * mass_g
                )
                entry['density_mass_g'] = float(entry['density_mass_g']) + mass_g
            composition_sums = entry['composition_mass_sums']
            assert isinstance(composition_sums, dict)
            for oxide, value in zip(oxides, composition_values):
                composition_sums[oxide] += value * mass_g

        phase_thermo = {}
        phase_compositions = {}
        for phase, entry in accumulated.items():
            mass_g = float(entry['mass_g'])
            if mass_g <= 0.0:
                continue
            density_mass_g = float(entry['density_mass_g'])
            phase_thermo[phase] = {
                'enthalpy': entry['enthalpy'],
                'entropy': entry['entropy'],
                'volume': entry['volume'],
                'heat_capacity_Cp': entry['heat_capacity_Cp'],
                'reference_mass_kg': mass_g / 1000.0,
                'density_kg_m3': (
                    float(entry['density_mass_sum']) / density_mass_g
                    if density_mass_g > 0.0 else None
                ),
            }
            composition_sums = entry['composition_mass_sums']
            assert isinstance(composition_sums, dict)
            phase_compositions[phase] = {
                oxide: float(value) / mass_g
                for oxide, value in composition_sums.items()
            }
        return {
            'phase_thermo': phase_thermo,
            'phase_compositions': phase_compositions,
            'phase_instances': phase_instances,
            'non_finite_phase_columns': tuple(omitted_phase_columns),
        }

    @staticmethod
    def _phase_species_from_instances(
        phase_instances: List[Mapping[str, object]],
        *,
        repair_notices: Optional[List[str]] = None,
    ) -> tuple[Dict[str, Dict[str, float]], Dict[str, Dict[str, float]]]:
        species_mol: Dict[str, Dict[str, float]] = {}
        species_kg: Dict[str, Dict[str, float]] = {}
        for instance in phase_instances:
            instance_id = str(instance['instance_id'])
            mass_kg = float(instance.get('physical_mass_kg') or 0.0)
            if not math.isfinite(mass_kg) or mass_kg <= 0.0:
                continue
            formula_token = str(
                instance.get('formula_or_endmember_token') or ''
            ).strip()
            if not str(instance.get('phase') or '').startswith('liquid'):
                try:
                    molar_mass = (
                        _MELTSBackendSupport._alphamelts_formula_molar_mass_kg_mol(
                            formula_token
                        )
                    )
                except ValueError:  # solver tokens are not always formulas
                    molar_mass = 0.0
                    if repair_notices is not None:
                        repair_notices.append(
                            'SR14:alphamelts_phase_species_repaired '
                            'producer=AlphaMELTS field=phase_species '
                            f'phase={str(instance.get("phase") or "")!r} '
                            f'token={formula_token!r} action=fallback '
                            'reason=unparseable_phase_formula '
                            'selected_source=returned_oxide_composition'
                        )
                if molar_mass > 0.0 and math.isfinite(molar_mass):
                    species_kg[instance_id] = {formula_token: mass_kg}
                    species_mol[instance_id] = {
                        formula_token: mass_kg / molar_mass
                    }
                    continue

            composition = dict(instance.get('composition_wt_pct') or {})
            instance_kg: Dict[str, float] = {}
            instance_mol: Dict[str, float] = {}
            for species, raw_wt_pct in composition.items():
                wt_pct = float(raw_wt_pct)
                if not math.isfinite(wt_pct) or wt_pct <= 0.0:
                    continue
                component_kg = mass_kg * wt_pct / 100.0
                molar_mass = resolve_species_formula(
                    str(species)
                ).molar_mass_kg_per_mol()
                instance_kg[str(species)] = component_kg
                instance_mol[str(species)] = component_kg / molar_mass
            if instance_kg:
                species_kg[instance_id] = instance_kg
                species_mol[instance_id] = instance_mol
        return species_mol, species_kg

    @staticmethod
    def _alphamelts_formula_molar_mass_kg_mol(formula: str) -> float:
        # AlphaMELTS annotates oxidation state with prime marks (for example
        # Fe'' in olivine).  Charge does not alter elemental molar mass.
        formula = formula.replace("'", '').replace('"', '')
        tokens = re.findall(r'[A-Z][a-z]?|[()]|\d+(?:\.\d+)?', formula)
        if not tokens or ''.join(tokens) != formula:
            raise ValueError(f'invalid AlphaMELTS formula token {formula!r}')

        def parse_group(index: int, *, nested: bool) -> tuple[Dict[str, float], int]:
            atoms: Dict[str, float] = {}
            while index < len(tokens):
                token = tokens[index]
                if token == ')':
                    if not nested:
                        raise ValueError(f'unmatched formula close in {formula!r}')
                    return atoms, index + 1
                if token == '(':
                    group, index = parse_group(index + 1, nested=True)
                    multiplier = 1.0
                    if index < len(tokens) and re.fullmatch(
                        r'\d+(?:\.\d+)?', tokens[index]
                    ):
                        multiplier = float(tokens[index])
                        index += 1
                    for element, count in group.items():
                        atoms[element] = atoms.get(element, 0.0) + count * multiplier
                    continue
                if token not in ATOMIC_WEIGHTS_G_PER_MOL:
                    raise ValueError(f'invalid element in {formula!r}')
                index += 1
                count = 1.0
                if index < len(tokens) and re.fullmatch(
                    r'\d+(?:\.\d+)?', tokens[index]
                ):
                    count = float(tokens[index])
                    index += 1
                atoms[token] = atoms.get(token, 0.0) + count
            if nested:
                raise ValueError(f'unclosed formula group in {formula!r}')
            return atoms, index

        atoms, final_index = parse_group(0, nested=False)
        if final_index != len(tokens) or not atoms:
            raise ValueError(f'invalid AlphaMELTS formula token {formula!r}')
        return sum(
            ATOMIC_WEIGHTS_G_PER_MOL[element] * count
            for element, count in atoms.items()
        ) / 1000.0

    def _parse_composition_table(
        self,
        output: str,
        *,
        table_name: str,
    ) -> dict[str, float]:
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        header_index = next(
            (
                index for index, line in enumerate(lines)
                if line.startswith('index ')
                and all(name in line.split() for name in ('Pressure', 'Temperature', 'mass'))
            ),
            None,
        )
        if header_index is None:
            if lines:
                raise ValueError(f'{table_name} lacks parseable header')
            return {}
        headers = lines[header_index].split()
        oxides = headers[headers.index('mass') + 1:]
        if not oxides or header_index + 1 >= len(lines):
            raise ValueError(f'{table_name} lacks composition row')
        values = lines[header_index + 1].split()
        if values[-1:] == ['---']:
            try:
                mass_g = float(values[headers.index('mass')])
            except (IndexError, ValueError) as exc:
                raise ValueError(f'{table_name} malformed empty row') from exc
            if mass_g != 0.0:
                raise ValueError(f'{table_name} non-zero mass uses --- sentinel')
            return {}
        if len(values) != len(headers):
            raise ValueError(
                f'{table_name} row width {len(values)} != header width {len(headers)}'
            )
        try:
            return {
                oxide: float(values[headers.index(oxide)])
                for oxide in oxides
            }
        except ValueError as exc:
            raise ValueError(f'{table_name} has non-numeric composition') from exc

    def _extract_subprocess_activity_mapping(self, output: str) -> dict:
        lines = output.splitlines()
        activities: Dict[str, float] = {}
        for line in lines:
            activities.update(self._activity_assignments_from_line(line))
        for idx, line in enumerate(lines):
            if 'activit' not in line.lower():
                continue
            activities.update(self._activity_pairs_from_line(line))
            if re.fullmatch(
                r'\s*(?:[A-Za-z][A-Za-z0-9 _-]*\s+)?activities\s*:\s*',
                line,
                flags=re.IGNORECASE,
            ):
                table = self._activity_table_after(lines, idx)
                if table:
                    activities.update(table)
        return activities

    def _activity_assignments_from_line(self, line: str) -> dict:
        if 'activit' not in line.lower():
            return {}
        number = r'([0-9.+\-Ee]+)'
        name = r'([A-Za-z][A-Za-z0-9_]*(?:_Liq)?)'
        patterns = (
            rf'\bactivity(?:\s+of)?\s+{name}\s*[=:]\s*{number}',
            rf'\b{name}\s+activity\s*[=:]\s*{number}',
        )
        activities: Dict[str, float] = {}
        for pattern in patterns:
            for match in re.finditer(pattern, line, flags=re.IGNORECASE):
                activities[match.group(1)] = float(match.group(2))
        return activities

    def _activity_pairs_from_line(self, line: str) -> dict:
        if ':' not in line:
            return {}
        activities: Dict[str, float] = {}
        for match in re.finditer(
            r'([^\s,=]+)\s*=\s*([^\s,]+)',
            line.split(':', 1)[1],
        ):
            name, raw_value = match.groups()
            if (
                self._looks_like_activity_label(name)
                and self._is_number(raw_value)
            ):
                activities[name] = float(raw_value)
        return activities

    def _activity_table_after(self, lines: list[str], idx: int) -> dict:
        if not lines[idx].strip().endswith(':'):
            return {}
        table_lines = [
            line.strip()
            for line in lines[idx + 1:min(idx + 6, len(lines))]
            if line.strip()
        ]
        if len(table_lines) < 2:
            return {}
        names = table_lines[0].split()
        value_tokens = table_lines[1].split()
        if (
            names
            and all(self._looks_like_activity_label(name) for name in names)
            and len(value_tokens) == len(names)
            and all(self._is_number(token) for token in value_tokens)
        ):
            return {
                name: float(value)
                for name, value in zip(names, value_tokens)
            }
        return {}

    def _looks_like_activity_label(self, name: object) -> bool:
        label = str(name).strip().strip(',')
        return bool(re.fullmatch(
            r'(?:[A-Z][a-z]?\d*|\((?:[A-Z][a-z]?\d*)+\)\d*)+(?:_Liq)?',
            label,
        ))

    def _parse_single_point_stdout(self, output: str, *,
                                   requested_temperature_C: float,
                                   pressure_bar: float,
                                   fO2_log: Optional[float],
                                   total_input_kg: float,
                                   warnings=None,
                                   diagnostics: Optional[
                                       Mapping[str, object]
                                   ] = None,
                                   success_diagnostics: Optional[
                                       Mapping[str, object]
                                   ] = None,
                                   run_mode: AlphaMELTSSubprocessRunMode,
                                   system_output: str,
                                   fO2_constraint: Mapping[str, object],
                                   redox_mode: Optional[str] = None,
                                   table_outputs: Optional[
                                       Mapping[str, str]
                                   ] = None,
                                   gas_only_fo2_log: Optional[float] = None,
                                   ) -> EquilibriumResult:
        physical_input_kg = float(total_input_kg)
        if not math.isfinite(physical_input_kg) or physical_input_kg <= 0.0:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_PARSE_EMPTY_OUTPUT,
                f'invalid physical input mass {total_input_kg!r}',
            )
        executed_temperatures_C = self._parse_executed_temperatures_C(output)
        tables = dict(table_outputs or {})
        missing_tables = [
            table_name
            for table_name in (
                'System_main_tbl.txt',
                'Phase_main_tbl.txt',
                'Solid_comp_tbl.txt',
                'Bulk_comp_tbl.txt',
                'Liquid_comp_tbl.txt',
            )
            if table_outputs is not None
            and not str(tables.get(table_name) or '').strip()
        ]
        try:
            system_values = self._parse_system_main_output(system_output)
            phase_values = self._parse_phase_main_output(
                tables.get('Phase_main_tbl.txt', '')
            )
            solid_composition = self._parse_composition_table(
                tables.get('Solid_comp_tbl.txt', ''),
                table_name='Solid_comp_tbl.txt',
            )
            bulk_composition = self._parse_composition_table(
                tables.get('Bulk_comp_tbl.txt', ''),
                table_name='Bulk_comp_tbl.txt',
            )
            liquid_table_composition = self._parse_composition_table(
                tables.get('Liquid_comp_tbl.txt', ''),
                table_name='Liquid_comp_tbl.txt',
            )
        except ValueError as exc:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_SYSTEM_OUTPUT_MISSING,
                str(exc),
            ) from exc
        phase_thermo = dict(phase_values.get('phase_thermo') or {})
        phase_compositions = dict(
            phase_values.get('phase_compositions') or {}
        )
        phase_instances = [
            dict(instance)
            for instance in phase_values.get('phase_instances') or []
        ]
        if liquid_table_composition:
            phase_compositions['liquid'] = liquid_table_composition
        stable_verdict = re.search(r'<> Stable .+ assemblage achieved\.', output)

        phases_present: List[str] = []
        phase_masses_kg: Dict[str, float] = {}
        liquid_composition_wt_pct: Dict[str, float] = {}
        liquid_fraction: Optional[float] = None
        result_warnings = list(warnings or [])
        activity_coefficients = self._extract_subprocess_activity_mapping(output)
        liquidus_C = self._parse_liquidus_C(output)
        if liquidus_C is not None:
            result_warnings.append(f'AlphaMELTS liquidus_C={liquidus_C:.3f}')
        lines = output.splitlines()
        stable_indices = [
            index for index, line in enumerate(lines)
            if re.search(r'<> Stable .+ assemblage achieved\.', line)
        ]
        phase_lines = lines[stable_indices[-1]:] if stable_indices else lines
        phase_instance_masses_kg: Dict[str, float] = {}
        for idx, line in enumerate(phase_lines):
            stripped = line.strip()
            if stripped.startswith('liquid:'):
                if 'liquid' not in phases_present:
                    phases_present.append('liquid')
                headers = stripped.split(':', 1)[1].split()
                if idx + 1 < len(phase_lines):
                    values = phase_lines[idx + 1].split()
                    if len(values) >= 2 and values[1] == 'g':
                        try:
                            phase_masses_kg['liquid'] = float(values[0]) / 1000.0
                        except ValueError:
                            pass
                        for oxide, raw in zip(headers, values[2:]):
                            try:
                                liquid_composition_wt_pct[oxide] = float(raw)
                            except ValueError:
                                continue

            phase_match = re.match(
                r'^([A-Za-z][A-Za-z0-9_\-]*):\s+'
                r'([0-9.+\-Ee]+)\s+g\b',
                stripped,
            )
            if phase_match:
                phase_instance = phase_match.group(1)
                phase = re.sub(r'\d+$', '', phase_instance)
                if phase != 'liquid' and phase not in phases_present:
                    phases_present.append(phase)
                try:
                    mass_g = float(phase_match.group(2))
                except ValueError:
                    mass_g = 0.0
                if mass_g > 0.0:
                    mass_kg = mass_g / 1000.0
                    phase_masses_kg[phase] = (
                        phase_masses_kg.get(phase, 0.0) + mass_kg
                    )
                    phase_instance_masses_kg[phase_instance] = (
                        phase_instance_masses_kg.get(phase_instance, 0.0)
                        + mass_kg
                    )

            melt_match = re.search(
                r'Melt fraction\s*=\s*([0-9.+\-Ee]+)', stripped)
            if melt_match:
                liquid_fraction = float(melt_match.group(1))

        failure_reason = self._subprocess_failure_reason(output)
        if failure_reason is not None:
            result_warnings.append(failure_reason)
            if not executed_temperatures_C:
                raise _alphamelts_backend_failure_error(
                    ALPHAMELTS_REASON_EXECUTED_T_MISSING,
                    failure_reason,
                )
            if (
                run_mode is AlphaMELTSSubprocessRunMode.ISOTHERMAL
                and any(
                    not math.isclose(
                        value,
                        float(requested_temperature_C),
                        rel_tol=0.0,
                        abs_tol=ALPHAMELTS_EXECUTED_T_TOLERANCE_C,
                    )
                    for value in executed_temperatures_C
                )
            ):
                raise _alphamelts_backend_failure_error(
                    ALPHAMELTS_REASON_EXECUTED_T_MISMATCH,
                    f'requested={float(requested_temperature_C):.9g} C; '
                    f'executed={executed_temperatures_C!r} C',
                )
            failure_temperature_C = executed_temperatures_C[-1]
            return self._emit_equilibrium_result(
                temperature_C=failure_temperature_C,
                requested_temperature_C=requested_temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                warnings=result_warnings,
                status='out_of_domain',
                diagnostics=self._diagnostics_with_backend_status_reason(
                    diagnostics,
                    backend_status='out_of_domain',
                    reason=ALPHAMELTS_REASON_NO_CONVERGENCE,
                ),
            )
        if not phases_present:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_PARSE_EMPTY_OUTPUT,
                'no parseable phase assemblage',
            )
        if missing_tables:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_SYSTEM_OUTPUT_MISSING,
                'AlphaMELTS table suite missing: '
                + ', '.join(missing_tables),
            )
        if not executed_temperatures_C:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_EXECUTED_T_MISSING
            )
        executed_temperature_C = executed_temperatures_C[-1]
        if run_mode is AlphaMELTSSubprocessRunMode.ISOTHERMAL:
            # Compare executed vs the binary32-contract request (the engine
            # determinant; string form is ALPHAMELTS_MELTS_FILE_TEMPERATURE_DECIMALS).
            # abs_tol is 2*ulp_max over |T|<4096 C (see
            # ALPHAMELTS_EXECUTED_T_TOLERANCE_C). Adjacent binary32 buckets
            # near 952 C still pass; this refuses large disobedience, not
            # every distinct float32 setpoint.
            mismatches = [
                value for value in executed_temperatures_C
                if not math.isclose(
                    value,
                    float(requested_temperature_C),
                    rel_tol=0.0,
                    abs_tol=ALPHAMELTS_EXECUTED_T_TOLERANCE_C,
                )
            ]
            if mismatches:
                raise _alphamelts_backend_failure_error(
                    ALPHAMELTS_REASON_EXECUTED_T_MISMATCH,
                    f'requested={float(requested_temperature_C):.9g} C; '
                    f'executed={mismatches!r} C; '
                    f'tolerance={ALPHAMELTS_EXECUTED_T_TOLERANCE_C:g} C',
                )
        if not system_values:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_SYSTEM_OUTPUT_MISSING,
                'System_main_tbl.txt missing or unparseable',
            )
        table_temperature_C = system_values.get('temperature_C')
        if (
            table_temperature_C is not None
            and not math.isclose(
                float(table_temperature_C),
                executed_temperature_C,
                rel_tol=0.0,
                # Full 0.01 C print quantum; not the 0.005 C half-quantum
                # rounding bound. See ALPHAMELTS_SYSTEM_TABLE_T_TOLERANCE_C.
                abs_tol=ALPHAMELTS_SYSTEM_TABLE_T_TOLERANCE_C,
            )
        ):
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_EXECUTED_T_MISMATCH,
                f'stdout={executed_temperature_C:.9g} C; '
                f'system_table={float(table_temperature_C):.9g} C; '
                f'table_tolerance={ALPHAMELTS_SYSTEM_TABLE_T_TOLERANCE_C:g} C',
            )
        property_diagnostics = {
            key: system_values[key]
            for key in (
                'liquid_density_kg_m3',
                'liquid_viscosity_Pa_s',
                'system_enthalpy',
                'system_entropy',
                'system_volume',
                'system_heat_capacity_Cp',
                'system_dVdP',
                'system_dVdT',
                'system_fO2_delta_QFM',
                'system_solid_density_rhos',
                'system_phi',
                'system_chisqr',
            )
            if key in system_values
        }
        non_finite_columns = tuple(
            str(name)
            for name in (system_values.get('non_finite_system_columns') or ())
        )
        phase_non_finite_columns = tuple(
            str(name)
            for name in (phase_values.get('non_finite_phase_columns') or ())
        )
        # One notice for both tables. System column names stay first so the
        # system-row contract is unchanged when the phase table is finite.
        notice_columns = list(non_finite_columns)
        for name in phase_non_finite_columns:
            if name not in notice_columns:
                notice_columns.append(name)
        non_finite_notice: dict[str, object] | None = None
        if notice_columns:
            # The engine returned an assemblage, and some thermo cells are
            # nan. Keep the finite cells. Do not abort the run and do not
            # publish nan, or a silent 0, as an enthalpy or entropy.
            non_finite_notice = {
                'kind': 'alphamelts_system_property_notice',
                'reason': 'non_finite_system_property',
                'authority': 'alphamelts',
                'band': {'columns': notice_columns},
                'temperature_C': executed_temperature_C,
            }
            if non_finite_columns:
                result_warnings.append(
                    'AlphaMELTS system table omitted non-finite columns: '
                    + ', '.join(non_finite_columns)
                )
            if phase_non_finite_columns:
                result_warnings.append(
                    'AlphaMELTS phase table omitted non-finite columns: '
                    + ', '.join(phase_non_finite_columns)
                )
        result_diagnostics = self._merge_diagnostics(
            success_diagnostics,
            {
                'requested_temperature_C': float(requested_temperature_C),
                'executed_temperature_C': executed_temperature_C,
                'subprocess_run_mode': run_mode.value,
                'fO2_constraint': dict(fO2_constraint),
                'liquid_properties_source': 'System_main_tbl.txt',
                **property_diagnostics,
                'phase_instance_masses_solver_basis_kg': (
                    phase_instance_masses_kg
                ),
                **(
                    {'alphamelts_system_property_notice': non_finite_notice}
                    if non_finite_notice is not None
                    else {}
                ),
            },
        )
        fO2_header = str(system_values.get('fO2_header') or '')
        has_fO2_echo = (
            fO2_header.lower().startswith('fo2(absolute)')
            and system_values.get('fO2_value') is not None
        )
        gas_only = (
            gas_only_fo2_log is not None
            and math.isfinite(float(gas_only_fo2_log))
        )
        if (
            not has_fO2_echo
            and redox_mode != REDOX_MODE_NOT_AN_INPUT
            and not gas_only
        ):
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_SYSTEM_OUTPUT_MISSING,
                'System_main_tbl.txt lacks absolute engine fO2 echo',
            )
        executed_fO2_log = (
            float(system_values['fO2_value']) if has_fO2_echo else None
        )
        constraint_path = str(fO2_constraint.get('path') or '')
        requested_fO2_log = None
        if (
            constraint_path.lower() == 'absolute'
            and fO2_constraint.get('offset') is not None
        ):
            requested_fO2_log = float(
                _format_melts_file_fO2_offset(
                    float(fO2_constraint['offset'])
                )
            )
        echo_comparison_fO2_log = (
            requested_fO2_log
            if requested_fO2_log is not None
            else (None if fO2_log is None else float(fO2_log))
        )
        if (
            executed_fO2_log is not None
            and redox_mode != REDOX_MODE_NOT_AN_INPUT
            and not gas_only
        ):
            result_diagnostics['intrinsic_fO2_log'] = executed_fO2_log
        if gas_only:
            requested_fO2_log = float(gas_only_fo2_log)
            if executed_fO2_log is not None:
                result_diagnostics['intrinsic_fO2_log'] = executed_fO2_log
            result_diagnostics.update(
                fo2_gas_only_diagnostic(requested_fO2_log)
            )
            if FO2_GAS_ONLY_NOTICE not in result_warnings:
                result_warnings.append(FO2_GAS_ONLY_NOTICE)
        elif redox_mode == REDOX_MODE_NOT_AN_INPUT:
            result_diagnostics['fO2_output_status'] = 'not_reported'
            result_diagnostics['fO2_output_status_reason'] = (
                'not_an_input_default_column'
                if executed_fO2_log is not None
                else 'not_an_input_mode'
            )
        else:
            if executed_fO2_log is not None:
                result_diagnostics['engine_reported_fO2_log'] = executed_fO2_log
                result_diagnostics['printed_fO2_echo_log'] = executed_fO2_log
            if requested_fO2_log is not None:
                result_diagnostics['requested_fO2_log'] = requested_fO2_log
            result_diagnostics['engine_reported_fO2_header'] = fO2_header
        if (
            not gas_only
            and executed_fO2_log is not None
            and echo_comparison_fO2_log is not None
            and not math.isclose(
                executed_fO2_log,
                echo_comparison_fO2_log,
                rel_tol=0.0,
                abs_tol=ALPHAMELTS_FO2_ECHO_TOLERANCE_LOG10,
            )
        ):
            result_diagnostics.update({
                'operating_point_clamped': True,
                'fO2_clamped': True,
                'requested_fO2_log': echo_comparison_fO2_log,
                'solved_fO2_log': executed_fO2_log,
                'authoritative_for_requested_conditions': False,
                'authoritative_for_solved_conditions': True,
            })
            result_warnings.append(
                'AlphaMELTS solved at a different fO2: '
                f'requested={echo_comparison_fO2_log:g}, '
                f'solved={executed_fO2_log:g}'
            )
        if stable_verdict is None:
            result_warnings.append(
                'AlphaMELTS stable assemblage banner absent; accepted parseable phase rows'
            )
        solver_basis_kg = sum(phase_masses_kg.values())
        if not math.isfinite(solver_basis_kg) or solver_basis_kg <= 0.0:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_PARSE_EMPTY_OUTPUT,
                'phase rows have zero total solver-basis mass',
            )
        system_mass_g = system_values.get('system_mass_g')
        if system_mass_g is None:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_SYSTEM_OUTPUT_MISSING,
                'System_main_tbl.txt lacks engine system mass',
            )
        system_mass_kg = float(system_mass_g) / 1000.0
        displayed_phase_count = len(phase_instance_masses_kg) + int(
            'liquid' in phase_masses_kg
        )
        phase_mass_rounding_tolerance_kg = (
            max(1, displayed_phase_count)
            * ALPHAMELTS_PHASE_MASS_DISPLAY_RESOLUTION_G
            / 2.0
            / 1000.0
        )
        if not math.isclose(
            solver_basis_kg,
            system_mass_kg,
            rel_tol=1.0e-6,
            # Phase_main_tbl prints each phase mass to 0.001 g while
            # System_main_tbl retains more digits. abs_tol is half one printed
            # unit per displayed phase (0.0005 g → kg). math.isclose also
            # uses rel_tol=1e-6, which on a 1 kg solver basis allows ~0.001 g,
            # wider than that half-quantum abs_tol. Accepted closure is the
            # OR of those two terms, not the print-rounding bound alone.
            # Sanity: 1 kg basis, 0.00075 g gap, one displayed phase: half-
            # quantum abs_tol is 0.0005 g, but isclose still returns True via
            # rel_tol.
            abs_tol=max(1.0e-9, phase_mass_rounding_tolerance_kg),
        ):
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_PHASE_MASS_INCOMPLETE,
                f'parsed={solver_basis_kg * 1000.0:.9g} g; '
                f'system={float(system_mass_g):.9g} g',
            )
        normalized_phase_thermo = {}
        for phase, raw_values in phase_thermo.items():
            # alphaMELTS Phase_main_tbl extensive values use the solver's
            # modal-mass basis: H is J, S/Cp are J/K, and V is cm3. Convert
            # cm3 * 1e-6 = m3 and retain the pre-rescale phase mass so these
            # values cannot be mistaken for the physical batch basis below.
            normalized_phase_thermo[phase] = {
                'enthalpy_J': raw_values.get('enthalpy'),
                'entropy_J_K': raw_values.get('entropy'),
                'volume_m3': (
                    None
                    if raw_values.get('volume') is None
                    else float(raw_values['volume']) * 1.0e-6
                ),
                'heat_capacity_J_K': raw_values.get('heat_capacity_Cp'),
                'density_kg_m3': raw_values.get('density_kg_m3'),
                'reference_mass_kg': raw_values.get('reference_mass_kg'),
                'reference_basis': 'alphamelts_solver_phase_amount',
            }
        phase_thermo = normalized_phase_thermo
        system_volume_native = system_values.get('system_volume')
        system_volume_m3 = (
            None
            if system_volume_native is None
            else float(system_volume_native) * 1.0e-6
        )
        result_diagnostics['thermodynamic_basis'] = {
            'reference_basis': 'alphamelts_solver_system_amount',
            'reference_mass_kg': system_mass_kg,
            'system_enthalpy': {'units': 'J'},
            'system_entropy': {'units': 'J/K'},
            'system_volume': {'units': 'm3', 'source_units': 'cm3'},
            'system_heat_capacity_Cp': {'units': 'J/K'},
        }
        # Premise: alphaMELTS phase rows are modal masses on an arbitrary
        # solver basis; the adapter input carries the physical batch mass.
        # Algebra: m_i,physical = (m_i,basis / sum(m_basis)) * m_input.
        # Unit check: kg / kg * kg = kg. Sanity: phase masses now sum to the
        # caller's batch mass without changing modal fractions.
        mass_scale = physical_input_kg / solver_basis_kg
        phase_masses_kg = {
            phase: mass_kg * mass_scale
            for phase, mass_kg in phase_masses_kg.items()
        }
        for instance in phase_instances:
            instance['physical_mass_kg'] = (
                float(instance['solver_basis_mass_kg']) * mass_scale
            )
        phase_species_mol, phase_species_kg = (
            self._phase_species_from_instances(
                phase_instances,
                repair_notices=result_warnings,
            )
        )
        reported_fO2_log = (
            None
            if redox_mode == REDOX_MODE_NOT_AN_INPUT or gas_only
            else executed_fO2_log
        )
        printed_echo_log = None if gas_only else reported_fO2_log
        eq = self._emit_equilibrium_result(
            temperature_C=executed_temperature_C,
            requested_temperature_C=requested_temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=reported_fO2_log,
            requested_fO2_log=requested_fO2_log,
            printed_fO2_echo_log=printed_echo_log,
            phases_present=phases_present,
            phase_masses_kg=phase_masses_kg,
            phase_species_mol=phase_species_mol,
            phase_species_kg=phase_species_kg,
            phase_instances=phase_instances,
            liquid_fraction=liquid_fraction,
            liquid_composition_wt_pct=liquid_composition_wt_pct,
            liquid_viscosity_Pa_s=float(
                system_values['liquid_viscosity_Pa_s']
            ) if 'liquid_viscosity_Pa_s' in system_values else None,
            liquid_density_kg_m3=float(
                system_values['liquid_density_kg_m3']
            ) if 'liquid_density_kg_m3' in system_values else None,
            system_enthalpy=system_values.get('system_enthalpy'),
            system_entropy=system_values.get('system_entropy'),
            system_volume=system_volume_m3,
            system_heat_capacity_Cp=system_values.get(
                'system_heat_capacity_Cp'
            ),
            system_dVdP=system_values.get('system_dVdP'),
            system_dVdT=system_values.get('system_dVdT'),
            system_fO2_delta_QFM=system_values.get(
                'system_fO2_delta_QFM'
            ),
            system_solid_density_rhos=system_values.get(
                'system_solid_density_rhos'
            ),
            system_phi=system_values.get('system_phi'),
            system_chisqr=system_values.get('system_chisqr'),
            phase_thermo=phase_thermo,
            phase_compositions=phase_compositions,
            solid_composition_wt_pct=solid_composition,
            bulk_composition_wt_pct=bulk_composition,
            activity_coefficients=activity_coefficients,
            warnings=result_warnings,
            status='ok',
            diagnostics=result_diagnostics,
        )
        if liquidus_C is not None:
            eq.liquidus_T_C = float(liquidus_C)
        return eq

    def _subprocess_failure_reason(self, output: str) -> Optional[str]:
        if re.search(r'Quadratic convergence failure\. Aborting\.', output):
            return (
                'AlphaMELTS subprocess reported convergence failure: '
                'Quadratic convergence failure. Aborting.'
            )
        if re.search(r'Initial calculation failed', output):
            return (
                'AlphaMELTS subprocess reported convergence failure: '
                'Initial calculation failed.'
            )
        return None

    def _parse_petthermotools_result(self, results, *, temperature_C: float,
                                     pressure_bar: float,
                                     fO2_log: Optional[float],
                                     comp_wt: dict, total_input_kg: float = 0.1,
                                     require_solved_fo2: bool = False,
                                     warnings=None,
                                     diagnostics: Optional[
                                         Mapping[str, object]
                                     ] = None,
                                     ) -> EquilibriumResult:
        run_result = self._select_petthermotools_run(results)
        conditions = self._first_row_mapping(run_result.get('Conditions', {}))
        total_mass = self._first_number(conditions, ('mass', 'Mass'))
        solved_pressure_bar = self._first_number(
            conditions,
            ('P_bar', 'pressure_bar', 'Pressure_bar'),
        )
        if solved_pressure_bar is None:
            solved_pressure_bar = float(pressure_bar)
        solved_fO2_log = self._first_number(
            conditions,
            ('fO2_log', 'logfO2', 'log_fO2'),
        )
        if require_solved_fo2 and solved_fO2_log is None:
            return self._unapplied_absolute_fo2_result(
                temperature_C=temperature_C,
                pressure_bar=solved_pressure_bar,
                fO2_log=fO2_log,
                transport='python_api',
                warnings=list(warnings or []),
            )
        result_fO2_log = (
            float(solved_fO2_log)
            if solved_fO2_log is not None
            else (None if fO2_log is None else float(fO2_log))
        )
        fO2_diagnostics: dict[str, object] = {}
        fO2_warnings: list[str] = []
        if (
            solved_fO2_log is not None
            and fO2_log is not None
            and not math.isclose(
                result_fO2_log,
                float(fO2_log),
                rel_tol=0.0,
                abs_tol=1.0e-9,
            )
        ):
            fO2_diagnostics = {
                'operating_point_clamped': True,
                'fO2_clamped': True,
                'requested_fO2_log': float(fO2_log),
                'solved_fO2_log': result_fO2_log,
                'authoritative_for_requested_conditions': False,
                'authoritative_for_solved_conditions': True,
            }
            fO2_warnings.append(
                'PetThermoTools solved at a different fO2: '
                f'requested={float(fO2_log):g}, solved={result_fO2_log:g}'
            )

        phases_present: List[str] = []
        phase_masses_g: Dict[str, float] = {}
        for key, value in run_result.items():
            if not self._is_petthermotools_phase_key(key, value):
                continue
            phase = str(key)
            prop = self._first_row_mapping(run_result.get(f'{phase}_prop', {}))
            mass_g = self._first_number(prop, ('mass', 'Mass'))
            if mass_g is None:
                row = self._first_row_mapping(value)
                mass_g = self._first_number(row, ('mass', 'Mass'))
            if mass_g is not None and mass_g > 0.0:
                phase_name = phase[:-1] if phase.endswith('_Liq') else phase
                if phase_name not in phases_present:
                    phases_present.append(phase_name)
                phase_masses_g[phase_name] = mass_g

        physical_input_kg = float(total_input_kg)
        solver_basis_g = total_mass or sum(phase_masses_g.values())
        if (
            not math.isfinite(physical_input_kg)
            or physical_input_kg <= 0.0
            or not solver_basis_g
            or not math.isfinite(float(solver_basis_g))
            or float(solver_basis_g) <= 0.0
        ):
            raise MeltBackendError(
                'PetThermoTools phase mass scaling requires positive '
                'physical input and solver-basis masses'
            )
        # Premise: PetThermoTools phase masses are grams on its solver basis.
        # Algebra: m_i,physical = m_i,basis / m_total,basis * m_input.
        # Unit check: g / g * kg = kg. Sanity: changing batch size scales every
        # phase mass linearly while leaving liquid_fraction unchanged.
        phase_masses_kg = {
            phase: mass_g / float(solver_basis_g) * physical_input_kg
            for phase, mass_g in phase_masses_g.items()
        }
        liquid_fraction: Optional[float] = None
        liquid_composition_wt_pct = {}
        liquid_key = self._select_liquid_phase_key(run_result)
        if liquid_key is not None:
            liquid_row = self._first_row_mapping(run_result.get(liquid_key, {}))
            liquid_composition_wt_pct = self._extract_liquid_composition(
                liquid_row)
            liquid_mass = phase_masses_g.get(liquid_key)
            if liquid_mass is None:
                liquid_mass = phase_masses_g.get(
                    liquid_key[:-1] if liquid_key.endswith('_Liq') else liquid_key)
            if liquid_mass is not None and total_mass and total_mass > 0.0:
                liquid_fraction = liquid_mass / total_mass

        result_warnings = [*(warnings or []), *fO2_warnings]
        activity_repair_issues: list[dict[str, str]] = []
        failed_activity_sources: set[str] = set()
        activity_coefficients, activity_diagnostics = (
            self._extract_activity_mapping(
                run_result,
                liquid_composition_wt_pct=liquid_composition_wt_pct,
                repair_issues=activity_repair_issues,
                failed_conversion_sources=failed_activity_sources,
            )
        )
        if not activity_coefficients:
            activity_coefficients = (
                self._extract_activities_from_chemical_potentials(
                    run_result,
                    temperature_C=temperature_C,
                )
            )
            if activity_coefficients:
                activity_diagnostics = {
                    'diagnostic_activity_source': 'chemical_potential_mu_minus_mu0'
                }
        if not activity_coefficients:
            result_warnings.append(
                'PetThermoTools activity mapping empty (no direct table, '
                'gamma*x, phase field, or mu/mu0 path); '
                'activity-scaled Antoine fallback skipped'
            )
        selected_activity_source = str(
            activity_diagnostics.get('diagnostic_activity_source') or 'none'
        )
        result_warnings.extend(
            self._activity_repair_notice(issue, selected_activity_source)
            for issue in activity_repair_issues
            if issue.get('site') != 'uncacheable_conversion'
        )
        return self._emit_equilibrium_result(
            temperature_C=temperature_C,
            pressure_bar=solved_pressure_bar,
            fO2_log=result_fO2_log,
            phases_present=phases_present,
            phase_masses_kg=phase_masses_kg,
            liquid_fraction=liquid_fraction,
            liquid_composition_wt_pct=liquid_composition_wt_pct,
            activity_coefficients=activity_coefficients,
            warnings=result_warnings,
            status='ok',
            diagnostics=self._merge_diagnostics(
                diagnostics,
                fO2_diagnostics,
                activity_diagnostics,
            ),
        )

    def _select_petthermotools_run(self, results) -> dict:
        if isinstance(results, tuple) and results:
            results = results[0]
        if not isinstance(results, dict):
            return {'All': results}
        if any(key in results for key in ('Conditions', 'Mass', 'Input')):
            return results
        for value in results.values():
            if isinstance(value, tuple) and value:
                value = value[0]
            if isinstance(value, dict):
                return value
        return results

    def _first_row_mapping(self, table) -> dict:
        if table is None:
            return {}
        if isinstance(table, Mapping):
            return dict(table)
        if hasattr(table, 'empty') and bool(table.empty):
            return {}
        if hasattr(table, 'iloc'):
            row = table.iloc[0]
            if hasattr(row, 'to_dict'):
                return dict(row.to_dict())
        if hasattr(table, 'to_dict'):
            value = table.to_dict()
            if isinstance(value, Mapping):
                if all(isinstance(v, Mapping) for v in value.values()):
                    return {
                        key: next(iter(v.values()))
                        for key, v in value.items()
                        if v
                    }
                return dict(value)
        return {}

    def _first_number(self, values: Mapping[str, object],
                      keys: tuple[str, ...]) -> Optional[float]:
        for key in keys:
            if key in values and self._is_number(values[key]):
                return float(values[key])
        return None

    def _is_number(self, value) -> bool:
        try:
            return math.isfinite(float(value))
        except (TypeError, ValueError):
            return False

    def _is_petthermotools_phase_key(self, key: str, value) -> bool:
        name = str(key)
        if name in PETTHERMOTOOLS_NON_PHASE_KEYS:
            return False
        if name.endswith('_prop') or name.endswith('_keys'):
            return False
        if hasattr(value, 'empty'):
            return not bool(value.empty)
        if isinstance(value, Mapping):
            return bool(value)
        return False

    def _select_liquid_phase_key(self, results: Mapping[str, object]) -> Optional[str]:
        for key in results:
            name = str(key)
            if name.lower().startswith('liquid') and not name.endswith('_prop'):
                return name
        return None

    def _extract_liquid_composition(self, row: Mapping[str, object]) -> dict:
        composition = {}
        for key, value in row.items():
            if not self._is_number(value):
                continue
            # _canonical_oxide_name strips a trailing '_Liq' internally.
            oxide = self._canonical_oxide_name(str(key))
            if oxide == 'FeO_total':
                oxide = 'FeO'
            if oxide in MELTS_OXIDE_BASIS:
                composition[oxide] = float(value)
        return composition

    def _extract_activity_mapping(
        self,
        results: Mapping[str, object],
        *,
        liquid_composition_wt_pct: Mapping[str, float],
        repair_issues: Optional[List[dict[str, str]]] = None,
        failed_conversion_sources: Optional[set[str]] = None,
    ) -> tuple[dict, dict[str, object]]:
        skipped_sources: list[str] = []
        failed_sources = (
            failed_conversion_sources
            if failed_conversion_sources is not None
            else set()
        )
        for key in ('melt_oxide_activities',):
            if key not in results:
                continue
            row = self._first_row_mapping(results[key])
            mapped = self._finite_activity_mapping(
                row,
                source=key,
                repair_issues=repair_issues,
                failed_conversion_sources=failed_conversion_sources,
            )
            if mapped:
                self._record_skipped_activity_sources(
                    skipped_sources,
                    key,
                    repair_issues,
                    failed_sources,
                )
                return mapped, {'diagnostic_activity_source': key}
            skipped_sources.append(key)

        for key in ('activities', 'Activities'):
            if key not in results:
                continue
            row = self._liquid_activity_row_mapping(results[key])
            mapped = self._finite_activity_mapping(
                row,
                source=key,
                repair_issues=repair_issues,
                failed_conversion_sources=failed_conversion_sources,
            )
            if mapped:
                self._record_skipped_activity_sources(
                    skipped_sources,
                    key,
                    repair_issues,
                    failed_sources,
                )
                return mapped, {'diagnostic_activity_source': key}
            skipped_sources.append(key)

        coefficient_source = 'activity_coefficients_times_oxide_mole_fraction'
        if 'activity_coefficients' in results:
            row = self._liquid_activity_row_mapping(
                results['activity_coefficients']
            )
            if not row and isinstance(results['activity_coefficients'], Mapping):
                raw_coefficients = dict(results['activity_coefficients'])
                if raw_coefficients and all(
                    not isinstance(value, Mapping)
                    for value in raw_coefficients.values()
                ):
                    row = raw_coefficients
            mapped, gammas = self._activities_from_coefficients(
                row,
                liquid_composition_wt_pct,
                repair_issues=repair_issues,
            )
            if mapped:
                source_diagnostics = {
                    'diagnostic_activity_source': (
                        coefficient_source
                    ),
                    # gamma, before a = gamma * x. Not a second convention.
                    'reported_activity_coefficients': gammas,
                }
                self._record_skipped_activity_sources(
                    skipped_sources,
                    coefficient_source,
                    repair_issues,
                    failed_sources,
                )
                return mapped, source_diagnostics
            skipped_sources.append(coefficient_source)

        activities: Dict[str, float] = {}
        for key, value in results.items():
            name = str(key)
            if not name.endswith('_prop'):
                continue
            phase_name = name[: -len('_prop')]
            if not self._is_liquid_activity_phase(phase_name):
                continue
            row = self._first_row_mapping(value)
            for prop_name, prop_value in row.items():
                prop = str(prop_name)
                prop_lower = prop.lower()
                if prop_lower.endswith('_activity'):
                    species = prop[: -len('_activity')]
                elif prop_lower.startswith('activity_'):
                    species = prop[len('activity_'):]
                else:
                    continue
                if not self._looks_like_activity_label(species):
                    continue
                if not self._is_number(prop_value):
                    try:
                        invalid_value = float(prop_value)
                    except (TypeError, ValueError):
                        if failed_conversion_sources is not None:
                            failed_conversion_sources.add('phase_activity_fields')
                        continue
                    if repair_issues is not None:
                        repair_issues.append({
                            'site': 'SR02',
                            'source': 'phase_activity_fields',
                            'item': species,
                            'reason': (
                                'nonfinite_direct_activity'
                                if not math.isfinite(invalid_value)
                                else 'invalid_direct_activity'
                            ),
                        })
                    continue
                activities[species] = float(prop_value)
        mapped = self._finite_activity_mapping(
            activities,
            source='phase_activity_fields',
            repair_issues=repair_issues,
            failed_conversion_sources=failed_conversion_sources,
        )
        if mapped:
            source_diagnostics = {
                'diagnostic_activity_source': 'phase_activity_fields'
            }
            self._record_skipped_activity_sources(
                skipped_sources,
                'phase_activity_fields',
                repair_issues,
                failed_sources,
            )
            return mapped, source_diagnostics
        return {}, {}

    @staticmethod
    def _record_skipped_activity_sources(
        skipped_sources: List[str],
        selected_source: str,
        repair_issues: Optional[List[dict[str, str]]],
        failed_conversion_sources: set[str],
    ) -> None:
        if repair_issues is None:
            return
        for source in skipped_sources:
            if source == selected_source:
                continue
            has_value_repair = any(
                issue.get('source') == source
                and issue.get('site') in {'SR01', 'SR02'}
                for issue in repair_issues
            )
            if source in failed_conversion_sources and not has_value_repair:
                continue
            repair_issues.append({
                'site': 'SR13',
                'source': source,
                'item': 'activity_map',
                'reason': 'empty_source_skipped',
            })

    @staticmethod
    def _activity_repair_notice(
        issue: Mapping[str, str],
        selected_source: str,
    ) -> str:
        site = issue['site']
        source = issue['source']
        item = issue['item']
        reason = issue['reason']
        if site == 'SR13':
            return (
                'SR13:alphamelts_activity_source_repaired '
                'producer=PetThermoTools field=activity_source '
                f'source={source!r} action=skipped reason={reason} '
                f'selected_source={selected_source!r}'
            )
        if site == 'SR01':
            return (
                'SR01:alphamelts_gamma_repaired '
                'producer=PetThermoTools field=activity_coefficients '
                f'oxide={item!r} source={source!r} action=dropped '
                f'reason={reason} selected_source={selected_source!r}'
            )
        return (
            'SR02:alphamelts_direct_activity_repaired '
            'producer=PetThermoTools field=activity_map '
            f'oxide={item!r} source={source!r} action=dropped '
            f'reason={reason} alternate_source={selected_source!r}'
        )

    def _activities_from_coefficients(
        self,
        coefficients: Mapping[str, object],
        liquid_composition_wt_pct: Mapping[str, float],
        *,
        repair_issues: Optional[List[dict[str, str]]] = None,
    ) -> tuple[dict[str, float], dict[str, float]]:
        mole_amounts: dict[str, float] = {}
        for raw_name, raw_wt_pct in dict(liquid_composition_wt_pct or {}).items():
            oxide = canonical_melt_oxide_activity_name(raw_name)
            if oxide is None:
                continue
            wt_pct = float(raw_wt_pct)
            if not math.isfinite(wt_pct) or wt_pct < 0.0:
                raise MeltBackendError(
                    f'invalid liquid composition for activity conversion: '
                    f'{raw_name}={raw_wt_pct!r}'
                )
            molar_mass = resolve_species_formula(
                oxide
            ).molar_mass_kg_per_mol()
            mole_amounts[oxide] = wt_pct / molar_mass
        total_moles = sum(mole_amounts.values())
        if total_moles <= 0.0:
            return {}, {}

        activities: dict[str, float] = {}
        gammas: dict[str, float] = {}
        for raw_name, raw_gamma in dict(coefficients or {}).items():
            oxide = canonical_melt_oxide_activity_name(raw_name)
            if oxide is None or oxide not in mole_amounts:
                continue
            gamma = float(raw_gamma)
            if not math.isfinite(gamma) or gamma <= 0.0:
                if repair_issues is not None:
                    repair_issues.append({
                        'site': 'SR01',
                        'source': 'activity_coefficients_times_oxide_mole_fraction',
                        'item': str(oxide),
                        'reason': (
                            'nonfinite_gamma'
                            if not math.isfinite(gamma)
                            else 'nonpositive_gamma'
                        ),
                    })
                continue
            mole_fraction = mole_amounts[oxide] / total_moles
            # Premise: thermodynamic activity is a_i = gamma_i * x_i.
            # Algebra uses oxide mole fraction from wt_i / M_i normalized by
            # sum(wt_j / M_j). Unit check: gamma and x are dimensionless, so
            # activity is dimensionless. Sanity: gamma=0.5 and x=0.02 gives
            # a=0.01, not the 0.5 value that inflated vapor flux by 50x.
            gammas[str(raw_name)] = gamma
            activities[str(raw_name)] = gamma * mole_fraction
        return activities, gammas

    def _finite_activity_mapping(
        self,
        values: Mapping[str, object],
        *,
        source: str = 'direct_activity_map',
        repair_issues: Optional[List[dict[str, str]]] = None,
        failed_conversion_sources: Optional[set[str]] = None,
    ) -> dict:
        activities: Dict[str, float] = {}
        for raw_name, raw_value in dict(values or {}).items():
            if not self._looks_like_activity_label(raw_name):
                continue
            try:
                value = float(raw_value)
            except (TypeError, ValueError):
                if failed_conversion_sources is not None:
                    failed_conversion_sources.add(source)
                continue
            if value > 0.0 and math.isfinite(value):
                activities[str(raw_name)] = value
            elif repair_issues is not None:
                repair_issues.append({
                    'site': 'SR02',
                    'source': source,
                    'item': str(raw_name),
                    'reason': (
                        'nonfinite_direct_activity'
                        if not math.isfinite(value)
                        else 'nonpositive_direct_activity'
                    ),
                })
        return activities

    def _liquid_activity_row_mapping(self, table) -> dict:
        for row in self._activity_row_mappings(table):
            phase = self._activity_row_phase(row)
            if phase is None or not self._is_liquid_activity_phase(phase):
                continue
            return {
                key: value
                for key, value in row.items()
                if str(key).lower() not in {
                    'phase', 'phase_name', 'phasename', 'name',
                }
            }
        return {}

    def _activity_row_mappings(self, table) -> list[dict]:
        if table is None:
            return []
        if isinstance(table, Mapping):
            nested = [
                (key, value)
                for key, value in table.items()
                if isinstance(value, Mapping)
            ]
            if nested:
                rows = []
                for phase, row in nested:
                    mapped = dict(row)
                    mapped.setdefault('phase', phase)
                    rows.append(mapped)
                return rows
            return [dict(table)]
        if isinstance(table, (list, tuple)):
            return [dict(row) for row in table if isinstance(row, Mapping)]
        try:
            if hasattr(table, 'empty') and bool(table.empty):
                return []
            if hasattr(table, 'to_dict'):
                try:
                    records = table.to_dict('records')
                except TypeError:
                    records = None
                if isinstance(records, list):
                    return [
                        dict(row) for row in records
                        if isinstance(row, Mapping)
                    ]
            if hasattr(table, 'iterrows'):
                return [
                    dict(row.to_dict() if hasattr(row, 'to_dict') else row)
                    for _, row in table.iterrows()
                ]
        except (TypeError, ValueError):
            return []
        return []

    def _activity_row_phase(self, row: Mapping[str, object]) -> Optional[str]:
        for key in ('phase', 'Phase', 'phase_name', 'Phase Name', 'name', 'Name'):
            if key in row and row[key] is not None:
                return str(row[key])
        return None

    def _is_liquid_activity_phase(self, phase: object) -> bool:
        name = str(phase).strip().lower()
        return name == 'liq' or name.startswith('liquid')

    def _extract_activities_from_chemical_potentials(
        self,
        results: Mapping[str, object],
        *,
        temperature_C: float,
    ) -> dict:
        mu = self._extract_potential_mapping(
            results,
            (
                'chemical_potentials',
                'chem_potentials',
                'mu',
                'mu_oxides',
                'oxide_mu',
            ),
            ('_mu', '_chemical_potential'),
        )
        mu0 = self._extract_potential_mapping(
            results,
            (
                'standard_chemical_potentials',
                'pure_chemical_potentials',
                'reference_chemical_potentials',
                'mu0',
                'mu0_oxides',
                'oxide_mu0',
            ),
            ('_mu0', '_pure_mu', '_standard_mu', '_reference_mu'),
        )
        if not mu or not mu0:
            return {}
        T_K = float(temperature_C) + CELSIUS_TO_KELVIN_OFFSET
        raw_activities: Dict[str, float] = {}
        for species, mu_i in mu.items():
            if species not in mu0:
                continue
            try:
                activity = activity_from_chem_potential(mu_i, mu0[species], T_K)
            except (OverflowError, ValueError):
                continue
            if activity > 0.0 and math.isfinite(activity):
                raw_activities[str(species)] = activity
        return raw_activities

    def _extract_potential_mapping(
        self,
        results: Mapping[str, object],
        keys: tuple[str, ...],
        suffixes: tuple[str, ...],
    ) -> dict:
        for key in keys:
            if key in results:
                row = self._first_row_mapping(results[key])
                mapped = {
                    str(species): float(value)
                    for species, value in row.items()
                    if self._is_number(value)
                }
                if mapped:
                    return mapped
        potentials: Dict[str, float] = {}
        for key, value in results.items():
            name = str(key)
            if not name.endswith('_prop'):
                continue
            row = self._first_row_mapping(value)
            for prop_name, prop_value in row.items():
                if not self._is_number(prop_value):
                    continue
                prop = str(prop_name)
                prop_lower = prop.lower()
                for suffix in suffixes:
                    if prop_lower.endswith(suffix):
                        species = prop[: -len(suffix)]
                        if species:
                            potentials[species] = float(prop_value)
                        break
        return potentials

    def decompression_path(self, T_C: float, P_start_bar: float,
                           P_end_bar: float, dp_bar: float, *,
                           composition_kg: Optional[Dict[str, float]] = None,
                           composition_mol: Optional[Dict[str, float]] = None,
                           composition_mol_by_account: Optional[
                               Mapping[str, Mapping[str, float]]
                           ] = None,
                           species_formula_registry: Optional[
                               Mapping[str, object]
                           ] = None,
                           fO2_log: float = -9.0) -> list[EquilibriumResult]:
        if composition_mol_by_account is not None:
            unsupported = self._unsupported_accounts(composition_mol_by_account)
            if unsupported:
                return [
                    self._domain_gate_result(
                        T_C,
                        P_start_bar,
                        fO2_log,
                        [
                            'unsupported ledger accounts present: '
                            + ', '.join(
                                f'{account}={species}'
                                for account, species in sorted(unsupported.items())
                            )
                        ],
                    )
                ]
            composition_mol = dict(
                composition_mol_by_account.get('process.cleaned_melt', {}))
        if composition_mol is not None:
            composition_kg = {
                species: float(mol)
                * resolve_species_formula(
                    species,
                    species_formula_registry,
                ).molar_mass_kg_per_mol()
                for species, mol in composition_mol.items()
                if float(mol) > 0.0
            }
        if composition_kg is None:
            raise ValueError('decompression_path requires composition input')
        total_input_kg = sum(
            float(mass_kg)
            for mass_kg in composition_kg.values()
            if math.isfinite(float(mass_kg)) and float(mass_kg) > 0.0
        )

        raw_comp_wt = self._composition_kg_to_wt_pct(composition_kg)
        domain_rejection = self._domain_gate(
            raw_comp_wt,
            temperature_C=T_C,
            pressure_bar=P_start_bar,
            fO2_log=fO2_log,
        )
        if domain_rejection is not None:
            return [domain_rejection]
        commissioning_warnings: List[str] = []
        commissioning_fields = self._apply_engine_commissioning(
            raw_comp_wt,
            temperature_C=T_C,
            pressure_bar=P_start_bar,
            fO2_log=fO2_log,
            warnings=commissioning_warnings,
        )
        comp_wt = self._normalize_composition_to_melts_basis(raw_comp_wt)
        ptt = self._require_petthermotools_runtime()
        ptt_comp = self._to_petthermotools_liq_comp(comp_wt)
        self._melts_model_code()
        if not hasattr(ptt, 'isothermal_decompression'):
            raise AttributeError(
                'PetThermoTools isothermal_decompression API not found'
            )
        try:
            results = self._run_petthermotools_isolated(
                'isothermal_decompression',
                kwargs={
                    'Model': self._model,
                    'bulk': ptt_comp,
                    'T_C': T_C,
                    'P_start_bar': P_start_bar,
                    'P_end_bar': P_end_bar,
                    'dp_bar': dp_bar,
                    'fO2_buffer': self._redox_buffer,
                    'fO2_offset': self._fo2_offset,
                    'multi_processing': False,
                },
            )
        except Exception:
            self._mode = None
            raise
        if isinstance(results, Mapping) and all(
            isinstance(value, Mapping) for value in results.values()
        ):
            runs = list(results.values())
        else:
            runs = [results]
        result_warnings = [
            *self._last_normalization_warnings,
            *commissioning_warnings,
        ]
        return [
            self._parse_petthermotools_result(
                run,
                temperature_C=T_C,
                pressure_bar=P_start_bar,
                fO2_log=fO2_log,
                comp_wt=comp_wt,
                total_input_kg=total_input_kg,
                require_solved_fo2=True,
                warnings=result_warnings,
                diagnostics=commissioning_fields,
            )
            for run in runs
        ]

    # ------------------------------------------------------------------
    # Vapor pressure helpers
    # ------------------------------------------------------------------

    def _builtin_vapor_projection_for_subprocess(
        self,
        eq: EquilibriumResult,
    ) -> tuple[Dict[str, float], Dict[str, str], Dict[str, object]]:
        from simulator.melt_regime import MeltRegime, melt_regime
        # None liquid_fraction is unknown phase state, not proof of FROZEN.
        # Only exact zero (via melt_regime epsilon=0) may claim no_liquid_phase.
        if eq.liquid_fraction is None:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_VAPOR_PROJECTION_EMPTY,
                'liquid_fraction is None; refusing frozen zero vapor map '
                '(unknown liquid fraction is not proof of no liquid phase)',
            )
        if melt_regime(
            liquid_fraction=float(eq.liquid_fraction), epsilon=0.0
        ) is MeltRegime.FROZEN:
            return {}, {}, {'vapor_pressure_zero_reason': 'no_liquid_phase'}
        if not eq.liquid_composition_wt_pct:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_VAPOR_PROJECTION_EMPTY,
                'missing solved liquid composition for positive liquid fraction',
            )

        from engines.builtin.vapor_pressure import (
            BUILTIN_VAPOR_BELOW_400K_ZERO_REASON,
            BuiltinVaporPressureProvider,
        )
        from simulator.chemistry.offgas_fo2 import (
            _oxygen_atom_partial_pressure_bar,
        )
        from simulator.chemistry.kernel.capabilities import ChemistryIntent
        from simulator.chemistry.kernel.dto import IntentRequest, ProviderAccountView

        provider = self._subprocess_vapor_pressure_provider
        if provider is None:
            data_path = (
                Path(__file__).resolve().parents[2]
                / 'data'
                / 'vapor_pressures.yaml'
            )
            with data_path.open(encoding='utf-8') as handle:
                vapor_data = load_cached_safe_yaml(handle.read()) or {}
            provider = BuiltinVaporPressureProvider(vapor_data)
            self._subprocess_vapor_pressure_provider = provider
        melt_mol = {}
        for species, wt_pct in eq.liquid_composition_wt_pct.items():
            mass_kg = float(wt_pct)
            if mass_kg <= 0.0:
                continue
            melt_mol[str(species)] = (
                mass_kg
                / resolve_species_formula(str(species)).molar_mass_kg_per_mol()
            )
        gas_fO2_log = (
            eq.requested_fO2_log
            if eq.requested_fO2_log is not None
            else eq.fO2_log
        )
        # The absolute request is the physical gas coordinate: MELTS received
        # it from the .12g melts-file offset, while System_main_tbl.txt only
        # confirms it to three decimals. Reusing that rounded echo quantizes
        # O2 and the vapor map at 1e-3 dex, so the existing 1e-12 dex
        # fixed-point solve cannot settle. Keeping the serialized request
        # makes the projected map continuous at the solver's root resolution.
        request = IntentRequest(
            intent=ChemistryIntent.VAPOR_PRESSURE,
            account_view=ProviderAccountView(
                accounts={'process.cleaned_melt': melt_mol},
                species_formula_registry={},
            ),
            temperature_C=eq.temperature_C,
            pressure_bar=eq.pressure_bar,
            fO2_log=gas_fO2_log,
            control_inputs={
                # The alphaMELTS fO2 is the melt-redox constraint. This
                # Transport pO2 and its floor come from the live environment
                # or configured diagnostic fallback, independently of melt fO2.
                'pO2_bar': self._vapor_transport_pO2_bar,
                'vacuum_floor_bar': self._vapor_transport_floor_bar,
                'pO2_admission': self._vapor_transport_pO2_admission,
                'intrinsic_fO2_log': gas_fO2_log,
            },
        )
        result = provider.dispatch(request)
        if result.status != 'ok':
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_VAPOR_PROJECTION_EMPTY,
                'provider refused vapor projection: '
                f'status={result.status!r}; warnings={list(result.warnings)!r}',
            )
        diagnostic = dict(result.diagnostic or {})
        audit = getattr(result, 'control_audit', None)
        if audit is not None:
            diagnostic['control_audit'] = {
                'requested': dict(audit.requested),
                'applied': dict(audit.applied),
                'notes': list(audit.notes),
            }
        pressures = dict(diagnostic.get('vapor_pressures_Pa') or {})
        sources = dict(diagnostic.get('vapor_pressures_source') or {})
        if not pressures:
            # The builtin provider's own below-400 K short-circuit is a
            # sourced empty map (reason + authority + band). Any other
            # status=ok empty map is still an unsourced contract failure.
            notice = diagnostic.get('vapor_pressure_authority_notice')
            if (
                diagnostic.get('vapor_pressure_zero_reason')
                == BUILTIN_VAPOR_BELOW_400K_ZERO_REASON
                and isinstance(notice, Mapping)
                and notice.get('reason') == BUILTIN_VAPOR_BELOW_400K_ZERO_REASON
                and notice.get('authority')
                and isinstance(notice.get('band'), Mapping)
            ):
                return {}, {}, diagnostic
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_VAPOR_PROJECTION_EMPTY,
                'provider returned status=ok with no vapor_pressures_Pa entries',
            )
        if set(pressures) != set(sources):
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_VAPOR_PROJECTION_EMPTY,
                'vapor pressure/source keys differ: '
                f'pressures={sorted(pressures)!r}; sources={sorted(sources)!r}',
            )
        if gas_fO2_log is None or not math.isfinite(float(gas_fO2_log)):
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_VAPOR_PROJECTION_EMPTY,
                'missing finite commanded fO2 for O and O2 vapor channels',
            )
        try:
            commanded_pO2_bar = 10.0 ** float(gas_fO2_log)
            oxygen_atom_p_bar = _oxygen_atom_partial_pressure_bar(
                eq.temperature_C + CELSIUS_TO_KELVIN_OFFSET,
                commanded_pO2_bar,
                extract_path=(
                    Path(__file__).resolve().parents[2]
                    / 'data'
                    / 'literature'
                    / 'extracts'
                    / 'nasa-cea-thermo.yaml'
                ),
            )
        except Exception as exc:  # noqa: BLE001 - keep thermo refusal typed
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_VAPOR_PROJECTION_EMPTY,
                f'cannot evaluate NASA CEA O2 dissociation: {exc}',
            ) from exc
        # With ideal gases fO2 = pO2. For O2 ⇌ 2O, CEA gives
        # ΔG° = 2G°(O) − G°(O2), Kp = exp(−ΔG°/RT), and
        # pO = P° sqrt(Kp * (pO2/P°)); both channels are returned in Pa.
        pressures['O2'] = commanded_pO2_bar * PA_PER_BAR
        pressures['O'] = oxygen_atom_p_bar * PA_PER_BAR
        sources['O2'] = 'commanded_fO2_ideal_gas'
        sources['O'] = 'NASA_CEA_O2_dissociation_equilibrium'
        diagnostic['vapor_pressures_Pa'] = dict(pressures)
        diagnostic['vapor_pressures_source'] = dict(sources)
        return pressures, sources, diagnostic

    def _vapor_pressures_via_vaporock_or_antoine(
        self,
        *,
        T_C: float,
        solved_melt_wt_pct: Mapping[str, float],
        liquid_fraction: Optional[float],
        fO2_log: float,
        pressure_bar: float,
        activities: Mapping[str, float],
    ) -> tuple[
        Dict[str, float],
        str | Dict[str, str] | VaporPressureActivityRefusal,
    ]:
        """
        Vapor partial pressures (Pa) for the post-equilibrium melt.

        Delegates to the real, tested ``VapoRockBackend`` helper —
        alphaMELTS does NOT re-implement oxide projection, the K /
        log10(bar)->Pa conversion, or the ``(g)``-suffix normalisation.
        The helper's ``EquilibriumResult.vapor_pressures_Pa`` is ALREADY
        in Pa; it is returned as-is (no second bar->Pa scale, no routing
        through any normalizer — a stray 1e5 here silently inflates the
        Hertz-Knudsen evaporation flux).

        VapoRock consumes absolute log10(fO2/bar) for the gas. Resolve it
        through the shadow provider's existing transport-pO2 boundary;
        ``fO2_log`` is the independent intrinsic melt-redox provenance.

        The melt fed to VapoRock is the composition alphaMELTS SOLVED
        (the equilibrium liquid), never the pre-equilibrium bulk. A zero
        ``liquid_fraction`` is a physical no-liquid state and returns an
        empty pressure map labelled ``no_liquid_phase``. A positive
        ``liquid_fraction`` with an empty solved liquid composition is a
        fail-loud solver/API contract violation.

        Returns ``(pressures_Pa, source_label_or_refusal)``. A volatile
        melt whose activity data cannot support every precursor returns an
        empty pressure map plus ``VaporPressureActivityRefusal``; the caller
        records that status-bearing facet refusal rather than asserting a
        physical zero or aborting the equilibrium run. On any non-``ok``
        VapoRock outcome it logs a WARN and explicitly calls the Antoine
        fallback; genuine library/solver contract failures remain labelled
        ``RuntimeError`` exceptions.
        """
        from simulator.melt_regime import (
            MeltRegime,
            liquid_fraction_invalidity,
            melt_regime,
        )

        try:
            liquid_fraction_value = float(liquid_fraction)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(
                'VapoRock vapor bridge liquid_fraction_invalid: '
                f'{liquid_fraction!r}'
            ) from exc
        if liquid_fraction_invalidity(liquid_fraction) is not None:
            raise RuntimeError(
                'VapoRock vapor bridge liquid_fraction_invalid: '
                f'{liquid_fraction!r}'
            )
        if melt_regime(
            liquid_fraction=liquid_fraction_value,
            epsilon=0.0,
        ) == MeltRegime.FROZEN:
            return {}, 'no_liquid_phase'

        # Composition alphaMELTS actually solved, projected to the
        # VapoRock helper by the canonical oxide names it filters on.
        # wt% are relative masses, so handing them in as composition_kg
        # is identical to real kg (project_melt_to_oxide_projection
        # renormalises to 100%); no separate mol path is needed.
        melt_wt = {
            str(oxide): float(value)
            for oxide, value in (solved_melt_wt_pct or {}).items()
            if self._is_number(value) and float(value) > 0.0
        }
        if not melt_wt:
            raise RuntimeError(
                'VapoRock vapor bridge missing_solved_liquid_composition: '
                'liquid_fraction > 0 but solved_melt_wt_pct is empty; '
                'refusing bulk-composition vapor fallback'
            )

        from engines.vaporock import VapoRockProvider
        from simulator.chemistry.kernel.capabilities import ChemistryIntent
        from simulator.chemistry.kernel.dto import IntentRequest, ProviderAccountView

        # Both potentials are log10(bar), but they describe different reservoirs.
        # For P_i ∝ (fO2/bar)^(-1/2), using melt -12 instead of gas -6
        # gives P_wrong/P_gas = 10^((-12 - (-6)) * -1/2) = 1000.
        # The ratio is dimensionless and tends to 1 when the potentials agree.
        fO2_log = VapoRockProvider._resolve_fO2_log(IntentRequest(
            intent=ChemistryIntent.VAPOR_PRESSURE,
            account_view=ProviderAccountView(
                accounts={}, species_formula_registry={},
            ),
            temperature_C=T_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            control_inputs={
                'pO2_bar': self._vapor_transport_pO2_bar,
                'vacuum_floor_bar': self._vapor_transport_floor_bar,
                'pO2_admission': self._vapor_transport_pO2_admission,
            },
        ))

        helper = self._vaporock_helper
        if helper is None or not helper.is_available():
            projection = self._activities_times_antoine_or_fail(
                T_C,
                dict(activities),
                dict(melt_wt),
                pO2_bar=10.0 ** float(fO2_log),
                context='VapoRock helper unavailable',
                use_melt_activity_ladder=True,
            )
            return self._finalize_antoine_projection(
                projection,
                base_source='antoine_fallback_from_vaporock',
            )

        try:
            result = helper.equilibrate(
                temperature_C=float(T_C),
                composition_kg=melt_wt,
                fO2_log=float(fO2_log),
                pressure_bar=float(pressure_bar),
            )
        except Exception as exc:  # noqa: BLE001 - re-raised labelled below
            raise RuntimeError(
                f'VapoRock vapor bridge failed: {exc}'
            ) from exc

        pressures = dict(result.vapor_pressures_Pa or {})
        if result.status != 'ok' or not pressures:
            detail = '; '.join(result.warnings) if result.warnings else (
                f'status={result.status}, empty vapor_pressures_Pa')
            result_status = str(result.status)
            result_diagnostics = getattr(result, 'diagnostics', None)
            diagnostics = (
                result_diagnostics
                if isinstance(result_diagnostics, Mapping)
                else {}
            )
            backend_reason = diagnostics.get('backend_status_reason')
            engine_exception = diagnostics.get('engine_exception')
            if (
                result_status in {'out_of_domain', 'not_converged'}
                and isinstance(backend_reason, str)
                and backend_reason
            ):
                reason_prefix = (
                    'nonconvergence'
                    if result_status == 'not_converged'
                    else result_status
                )
                reason_class = f'{reason_prefix}:{backend_reason}'
            elif (
                result_status == 'not_converged'
                and isinstance(engine_exception, str)
                and engine_exception
            ):
                reason_class = f'nonconvergence:{engine_exception}'
            else:
                reason_class = {
                    'not_converged': 'nonconvergence',
                    'non_authoritative': 'non_authoritative',
                    'unavailable': 'unavailable',
                    'out_of_domain': 'out_of_domain',
                    'ok': 'empty_pressures',
                }.get(result_status, 'unusable_status')
            from simulator.engine_local_config import warn_once_with_summary

            warn_once_with_summary(
                'simulator.melt_backend.alphamelts.vaporock_fallback:'
                f'{reason_class}',
                'VapoRock returned no usable vapor pressures '
                f'(reason={reason_class}; status={result_status}; '
                f'T={T_C:.6g} C; pressure={pressure_bar:.6g} bar; '
                f'detail={detail}); using activity x Antoine fallback rows '
                '(fit_target=pure_component_psat is a fit target, not a '
                'first-principles evidence class; pseudo rows are backsolved '
                'VapoRock curve-fits).',
                stacklevel=2,
            )
            projection = self._activities_times_antoine_or_fail(
                T_C,
                dict(activities),
                dict(melt_wt),
                pO2_bar=10.0 ** float(fO2_log),
                context=f'VapoRock status {result.status!r}',
                use_melt_activity_ladder=True,
            )
            return self._finalize_antoine_projection(
                projection,
                base_source='antoine_fallback_from_vaporock',
            )

        # ALREADY Pa — do not re-scale, do not normalize.
        return pressures, 'vaporock'

    def _activities_times_antoine_or_fail(
        self,
        T_C: float,
        activities: dict,
        comp_wt: dict,
        *,
        pO2_bar: float | None = None,
        context: str,
        use_melt_activity_ladder: bool = False,
    ) -> Dict[str, float] | VaporPressureActivityRefusal:
        table = self._load_vapor_pressure_table()
        if not table:
            raise RuntimeError(
                'AlphaMELTS vapor pressure fallback failed: vapor pressure '
                'data table is empty; refusing empty vapor_pressures_Pa '
                'because it would silently zero evaporation flux'
            )

        account_mol = (
            self._oxide_activity_account_mol_from_wt_pct(comp_wt)
            if use_melt_activity_ladder
            else None
        )
        temperature_K = float(T_C) + CELSIUS_TO_KELVIN_OFFSET
        pressures = self._activities_times_antoine(
            T_C,
            activities,
            comp_wt,
            pO2_bar=pO2_bar,
            account_mol=account_mol,
            use_melt_activity_ladder=use_melt_activity_ladder,
        )
        if isinstance(pressures, VaporPressureActivityRefusal):
            return pressures
        # Partial activity maps that omit melt-present volatiles (e.g. Na/K
        # when only FeO/SiO2 activities are present) would debit those
        # species as zero by omission. Refuse the whole projection.
        missing_precursor_species = self._antoine_precursor_species_missing_activity(
            comp_wt,
            table,
            activities,
            account_mol=account_mol,
            temperature_K=temperature_K,
            use_melt_activity_ladder=use_melt_activity_ladder,
        )
        if missing_precursor_species:
            return VaporPressureActivityRefusal(
                missing_precursor_species=tuple(missing_precursor_species),
                context=str(context),
            )
        if pressures:
            return pressures

        if not self._melt_has_antoine_vapor_precursor(comp_wt, table):
            return {}

        if not activities:
            reason = 'no activity coefficients were available'
        else:
            reason = 'no activity coefficients matched vapor-pressure species'
        raise RuntimeError(
            'AlphaMELTS vapor pressure fallback failed: '
            f'{reason} for volatile-bearing melt ({context}); refusing '
            'empty vapor_pressures_Pa because it would silently zero '
            'evaporation flux'
        )

    def _finalize_antoine_projection(
        self,
        projection: Dict[str, float] | VaporPressureActivityRefusal,
        *,
        base_source: str,
    ) -> tuple[
        Dict[str, float],
        str | Dict[str, str] | VaporPressureActivityRefusal,
    ]:
        if isinstance(projection, VaporPressureActivityRefusal):
            return {}, projection
        pressures = dict(projection)
        if not pressures:
            return {}, 'no_volatile_species'
        return (
            pressures,
            self._antoine_vapor_pressure_source_by_species(base_source, pressures),
        )

    @staticmethod
    def _antoine_uses_reaction_pressure(spec: Mapping[str, object]) -> bool:
        """Select the reaction owner for both pressure and provenance."""
        return bool(
            spec.get("reference_pressure_model")
            or spec.get("liquid_oxide_standard_reaction")
            or spec.get("pure_component_antoine")
            or spec.get("fit_target") == "standard_reaction_term"
        )

    def _antoine_vapor_pressure_source_by_species(
        self,
        base_source: str,
        pressures: Mapping[str, float],
    ) -> Dict[str, str]:
        from engines.builtin.vapor_pressure import (
            FIT_TARGET_STANDARD_REACTION,
            vapor_pressure_source_label,
        )

        table = self._load_vapor_pressure_table()
        notices = getattr(self, "_antoine_floor_inversion_notices", {}) or {}
        labels: Dict[str, str] = {}
        for species in pressures:
            spec = table.get(str(species), {})
            reaction_source = self._antoine_uses_reaction_pressure(spec)
            label = vapor_pressure_source_label(
                base_source,
                dict(spec, fit_target=FIT_TARGET_STANDARD_REACTION) if reaction_source else spec,
                coefficient_block="compiled_reference_pressure_model" if reaction_source else None,
            )
            notice = notices.get(str(species))
            if notice is not None:
                token = notice["reason"]
                if token not in str(label).split(":"):
                    label = f"{label}:{token}"
            labels[str(species)] = label
        return labels

    @staticmethod
    def _vapor_pressure_source_map(
        pressures: Mapping[str, float],
        source: str | Mapping[str, str] | VaporPressureActivityRefusal,
    ) -> Dict[str, str]:
        if isinstance(source, VaporPressureActivityRefusal):
            return {}
        if isinstance(source, Mapping):
            return {
                str(species): str(
                    source.get(str(species))
                    or source.get(species)
                    or 'unknown_vapor_pressure_source'
                )
                for species in pressures
            }
        return {
            str(species): str(source)
            for species in pressures
        }

    @staticmethod
    def _vapor_pressure_zero_diagnostics(
        diagnostics: Optional[Mapping[str, object]],
        pressures: Mapping[str, float],
        source: str | Mapping[str, str] | VaporPressureActivityRefusal,
    ) -> dict[str, object]:
        payload = dict(diagnostics or {})
        if isinstance(source, VaporPressureActivityRefusal):
            payload.setdefault('vapor_pressure_zero_reason', 'typed_refusal')
        if not pressures and source == 'no_volatile_species':
            payload.setdefault('vapor_pressure_zero_reason', 'no_volatile_species')
        return payload

    @staticmethod
    def _vapor_pressure_degraded_to_antoine(
        source: str | Mapping[str, str] | VaporPressureActivityRefusal,
    ) -> bool:
        if isinstance(source, VaporPressureActivityRefusal):
            return False
        labels = source.values() if isinstance(source, Mapping) else (source,)
        return any(
            str(label).startswith('antoine_fallback_from_vaporock')
            for label in labels
        )

    def _vapor_pressure_diagnostics(
        self,
        diagnostics: Optional[Mapping[str, object]],
        pressures: Mapping[str, float],
        source: str | Mapping[str, str] | VaporPressureActivityRefusal,
    ) -> dict[str, object]:
        payload = self._vapor_pressure_zero_diagnostics(
            diagnostics,
            pressures,
            source,
        )
        notices = getattr(self, "_antoine_floor_inversion_notices", None) or {}
        if notices:
            payload["pO2_floor_inversion_notices_by_species"] = {
                str(species): dict(notice)
                for species, notice in notices.items()
            }
        activity_sources = (
            getattr(self, "_antoine_activity_source_notices", None) or {}
        )
        if activity_sources:
            payload["activity_source_by_species"] = {
                str(species): dict(notice)
                for species, notice in activity_sources.items()
            }
        self._antoine_activity_source_notices = {}
        if isinstance(source, VaporPressureActivityRefusal):
            payload['vapor_pressure_backend_status'] = 'refused'
            payload['vapor_pressure_backend_status_reason'] = source.reason
            payload['vapor_pressure_refusal'] = source.diagnostic()
            payload['authoritative_for_requested_vapor_pressure'] = False
            return payload
        if self._vapor_pressure_degraded_to_antoine(source):
            # Facet-scoped honesty: the equilibrium solve answered the
            # requested conditions, so parent status/backend_status stay
            # intact; only the vapor-pressure facet lost VapoRock authority.
            # (magemin's out_of_domain precedent is for clamped operating
            # points, where the solve itself missed the request.)
            payload['vapor_pressure_backend_status'] = 'fallback'
            payload['vapor_pressure_backend_status_reason'] = (
                'vaporock_to_antoine_fallback'
            )
            payload['vapor_pressure_fallback_source'] = (
                'antoine_fallback_from_vaporock'
            )
            payload['authoritative_for_requested_vapor_pressure'] = False
        elif not self._vaporock_available:
            # Mark 'not_attempted' whenever VapoRock was never available — INCLUDING the
            # empty-pressures case. The complementary zero_reason (from
            # _vapor_pressure_zero_diagnostics above) explains WHY pressures are empty; this
            # facet backend_status separately reports the VapoRock backend was never tried, so
            # an operator can distinguish "unavailable (never attempted)" from authoritative.
            payload['vapor_pressure_backend_status'] = 'not_attempted'
            payload['vapor_pressure_backend_status_reason'] = (
                'vaporock_unavailable_not_attempted'
            )
        return payload

    def _activities_times_antoine(
        self,
        T_C: float,
        activities: Mapping[str, object],
        comp_wt: Mapping[str, object],
        *,
        pO2_bar: float | None = None,
        account_mol: Mapping[str, float] | None = None,
        use_melt_activity_ladder: bool = False,
    ) -> Dict[str, float] | VaporPressureActivityRefusal:
        """Project melt-source reactions when VapoRock is unavailable.

        Exact engine activities take precedence. AlphaMELTS can resolve a
        missing oxide activity from composition through the shared melt ladder.
        Pressure math belongs to the catalog/Ellingham owner, never to a
        pure-component wall-saturation sidecar in this adapter.
        """
        table = self._load_vapor_pressure_table()
        if not table or (not activities and not use_melt_activity_ladder):
            return {}
        from simulator.chemistry.ellingham_graph import (
            ELLINGHAM_THERMO,
            _antoine_reference_pressure_Pa,
            effective_equilibrium_pressure_Pa,
        )
        from engines.builtin.vapor_pressure import (
            _standard_reaction_pressure_Pa,
            melt_dissociation_pO2_floor_inversion_notice,
            warn_pseudo_vapor_pressure_fallback,
        )
        from simulator.vapour_rail.channels import (
            validate_physical_pO2_bar, _pO2_evaluation_notice,
        )

        T_K = float(T_C) + CELSIUS_TO_KELVIN_OFFSET
        if use_melt_activity_ladder and account_mol is None:
            account_mol = self._oxide_activity_account_mol_from_wt_pct(
                comp_wt
            )
        pressures: Dict[str, float] = {}
        missing_pO2_species: list[str] = []
        self._antoine_floor_inversion_notices = {}
        self._antoine_activity_source_notices = {}
        for species, spec in table.items():
            if species not in ELLINGHAM_THERMO and not spec.get('antoine'):
                # Retain this bridge's original oxide-gas request surface.
                continue
            if use_melt_activity_ladder:
                raw_activity, activity_notice = (
                    self._activity_for_vapor_species_with_composition(
                        species,
                        activities,
                        account_mol or {},
                        temperature_K=T_K,
                    )
                )
            else:
                raw_activity = self._activity_for_vapor_species(
                    species,
                    activities,
                )
                activity_notice = None
            if raw_activity is None or not self._is_number(raw_activity):
                continue
            if activity_notice is not None:
                self._antoine_activity_source_notices[str(species)] = (
                    activity_notice
                )
            reaction = spec.get('liquid_oxide_standard_reaction') or spec
            pO2_exponent = float(reaction.get('pO2_exponent', 0.0) or 0.0)
            uses_sidecar = bool(spec.get('pure_component_antoine'))
            uses_catalog = bool(spec.get('reference_pressure_model') or spec.get('liquid_oxide_standard_reaction'))
            if pO2_bar is None and (pO2_exponent or uses_sidecar or uses_catalog):
                missing_pO2_species.append(str(species))
                continue
            pO2_value = validate_physical_pO2_bar(pO2_bar) if pO2_bar is not None else 1.0
            if self._antoine_uses_reaction_pressure(spec):
                group = 'metals' if species in ELLINGHAM_THERMO else 'oxide_vapors'
                p_i = effective_equilibrium_pressure_Pa(
                    species, T_K, pO2_value, a_oxide=float(raw_activity),
                    vapor_pressure_data=(
                        getattr(self, '_vapor_pressure_catalog_payload', {group: {species: spec}})
                        if uses_catalog else {group: {species: spec}}
                    ),
                )
            else:
                # Legacy fitted reaction references are not elemental
                # sidecars. Preserve their projection through the owner.
                reference = _antoine_reference_pressure_Pa(spec.get('antoine') or {}, T_K)
                if reference is None:
                    continue
                p_i, _, _ = _standard_reaction_pressure_Pa(
                    P_reference_Pa=reference, oxide_activity_value=float(raw_activity),
                    activity_exponent=1.0, o2_term=None, o2_potential=None,
                )
            if p_i <= 0.0 or not math.isfinite(p_i):
                continue
            pressures[str(species)] = p_i
            notice = _pO2_evaluation_notice(pO2_value) or melt_dissociation_pO2_floor_inversion_notice(
                species=str(species), pressure_Pa=p_i,
                pO2_bar_used=pO2_value, pO2_exponent=pO2_exponent,
                pressure_rail="liquid_oxide_standard_reaction",
                fO2_log=math.log10(pO2_value),
                was_clamped=False,
            )
            if notice is not None:
                self._antoine_floor_inversion_notices[str(species)] = notice
            warn_pseudo_vapor_pressure_fallback(
                str(species), spec, self._pseudo_vapor_pressure_warning_seen,
                stacklevel=3,
            )
        if missing_pO2_species:
            return VaporPressureActivityRefusal(
                missing_precursor_species=tuple(missing_pO2_species),
                context='pO2_bar is required for melt-source pressure',
                reason='missing_input',
            )
        return pressures

    def _melt_has_antoine_vapor_precursor(
        self,
        comp_wt: Mapping[str, float],
        table: Mapping[str, Mapping[str, object]],
    ) -> bool:
        precursor_keys = set()
        for species in table:
            precursor_keys.update(
                ACTIVITY_KEYS_BY_VAPOR_SPECIES.get(str(species), (str(species),))
            )
        for species, wt_pct in (comp_wt or {}).items():
            if (
                str(species) in precursor_keys
                and self._is_number(wt_pct)
                and float(wt_pct) > 0.0
            ):
                return True
        return False

    def _antoine_precursor_species_missing_activity(
        self,
        comp_wt: Mapping[str, float],
        table: Mapping[str, Mapping[str, object]],
        activities: Mapping[str, object],
        *,
        account_mol: Mapping[str, float] | None = None,
        temperature_K: float | None = None,
        use_melt_activity_ladder: bool = False,
    ) -> list[str]:
        """Vapor species whose melt precursor is present but activity is not.

        A missing engine oxide activity is supported by the shared melt
        activity ladder when the solved liquid composition contains its oxide.
        """
        if use_melt_activity_ladder and account_mol is None:
            account_mol = self._oxide_activity_account_mol_from_wt_pct(
                comp_wt
            )
        missing: list[str] = []
        for vapor_species in table:
            activity_keys = ACTIVITY_KEYS_BY_VAPOR_SPECIES.get(
                str(vapor_species), (str(vapor_species),)
            )
            melt_has_precursor = False
            for key in activity_keys:
                wt = (comp_wt or {}).get(key)
                if self._is_number(wt) and float(wt) > 0.0:
                    melt_has_precursor = True
                    break
            if not melt_has_precursor:
                continue
            if use_melt_activity_ladder:
                raw, _notice = (
                    self._activity_for_vapor_species_with_composition(
                        str(vapor_species),
                        activities,
                        account_mol or {},
                        temperature_K=temperature_K,
                    )
                )
            else:
                raw = self._activity_for_vapor_species(
                    str(vapor_species),
                    activities,
                )
            if raw is None or not self._is_number(raw):
                missing.append(str(vapor_species))
        return sorted(missing)

    @staticmethod
    def _oxide_activity_account_mol_from_wt_pct(
        comp_wt: Mapping[str, object],
    ) -> dict[str, float]:
        """Convert solved oxide weight percentages to relative mole amounts."""
        account_mol: dict[str, float] = {}
        for raw_name, raw_wt_pct in (comp_wt or {}).items():
            oxide = canonical_melt_oxide_activity_name(str(raw_name))
            if oxide not in MELTS_OXIDE_BASIS:
                continue
            try:
                wt_pct = float(raw_wt_pct)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(wt_pct) or wt_pct <= 0.0:
                continue
            molar_mass = resolve_species_formula(
                oxide
            ).molar_mass_kg_per_mol()
            # Premise: all reported wt% share one mass basis, and n_i is
            # proportional to wt_i/M_i. Unit check: wt/M is mol per shared
            # mass unit; the common scale cancels in mole fractions. In a
            # pure-oxide limit the fraction is 1 and the owner returns a->1.
            account_mol[oxide] = account_mol.get(oxide, 0.0) + (
                wt_pct / molar_mass
            )
        return account_mol

    @staticmethod
    def _parent_oxide_for_vapor_species(species: str) -> str | None:
        keys = ACTIVITY_KEYS_BY_VAPOR_SPECIES.get(
            str(species), (str(species),)
        )
        return next(
            (
                oxide
                for key in keys
                if (oxide := canonical_melt_oxide_activity_name(key)) is not None
            ),
            None,
        )

    def _activity_for_vapor_species_with_composition(
        self,
        species: str,
        activities: Mapping[str, object],
        account_mol: Mapping[str, float],
        *,
        temperature_K: float | None = None,
    ) -> tuple[float | None, dict[str, object] | None]:
        direct = self._activity_for_vapor_species(species, activities)
        if direct is not None:
            return direct, None
        parent_oxide = self._parent_oxide_for_vapor_species(species)
        if parent_oxide is None:
            return None, None
        resolved = melt_oxide_activity(
            parent_oxide,
            account_mol,
            temperature_K=temperature_K,
        )
        if resolved is None:
            return None, None
        coefficient = melt_oxide_activity_coefficient(parent_oxide)
        if coefficient is None:
            rung = 'ideal_mixing'
            source = 'ideal'
        else:
            rung = 'published_gamma'
            source = resolved.citation
        notice = {
            'rung': rung,
            'source': source,
            'x': resolved.x_single_cation,
            'reason': 'alphaMELTS supplied no oxide-component activity',
        }
        if resolved.warning:
            notice['warning'] = resolved.warning
        return resolved.activity, notice

    @staticmethod
    def _activity_for_vapor_species(
        species: str,
        activities: Mapping[str, object],
    ) -> Optional[float]:
        """Return an engine activity only for the vapor key or its exact oxide."""
        keys = ACTIVITY_KEYS_BY_VAPOR_SPECIES.get(
            str(species), (str(species),)
        )
        target_oxide = _MELTSBackendSupport._parent_oxide_for_vapor_species(
            str(species)
        )
        if target_oxide is None:
            return None

        canonical_activities: dict[str, list[object]] = {}
        for raw_key, raw_activity in activities.items():
            key = canonical_melt_oxide_activity_name(raw_key) or str(raw_key)
            canonical_activities.setdefault(key, []).append(raw_activity)

        # A melt endmember activity cannot be converted into a pure-oxide
        # liquid activity without a matching standard-state definition.
        for key in keys:
            canonical_key = canonical_melt_oxide_activity_name(key) or key
            if canonical_key not in {str(species), target_oxide}:
                continue
            for raw_activity in canonical_activities.get(canonical_key, ()):
                try:
                    activity = float(raw_activity)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(activity):
                    return activity
        return None

    def _load_vapor_pressure_table(self) -> dict:
        if self._vapor_pressure_table is not None:
            return self._vapor_pressure_table
        path = (
            Path(__file__).parent.parent.parent
            / 'data'
            / 'vapor_pressures.yaml'
        )
        with open(path) as f:
            data = load_cached_safe_yaml(f.read()) or {}
        self._vapor_pressure_catalog_payload = data
        from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

        data = vapor_pressure_legacy_view(data)
        table = {}
        for group in ('metals', 'oxide_vapors'):
            for species, spec in (data.get(group) or {}).items():
                table[str(species)] = dict(spec or {})
        self._vapor_pressure_table = table
        return table

class AlphaMELTSBackend(_MELTSBackendSupport, RealBackendAuthority):
    """alphaMELTS subprocess/PetThermoTools backend."""

    backend_name = 'alphamelts'
    real_backend_family = RealBackendFamily.ALPHAMELTS


def resolve_alphamelts_transport_mode(
    value: object = None,
    *,
    backend: _MELTSBackendSupport | None = None,
) -> str:
    """Resolve a requested transport or discovery default to its active mode."""
    backend = backend or AlphaMELTSBackend()
    requested_mode = backend._normalize_mode(value)
    if requested_mode == 'python_api':
        return requested_mode

    engine_path, binary_path = backend._discover_subprocess_transport()
    backend._engine_path = engine_path
    backend._binary_path = binary_path
    if requested_mode == 'subprocess' or engine_path is not None:
        return 'subprocess'
    return 'python_api'
