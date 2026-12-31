"""Input and one native alphaMELTS invocation."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import signal
import struct
import subprocess
import time
from typing import Mapping

logger = logging.getLogger(__name__)

ALPHAMELTS_REAP_GRACE_S = 1.0
# ``nm -u`` plus ``strings`` verify that the supported alphamelts2 2.3.1
# artifact has no fork, spawn, exec, system, or setsid surface. Arbitrary
# launchers that detach a descendant are outside this process-group contract.
ALPHAMELTS_DESCENDANT_CONTAINMENT = 'process_group'

# MELTS-file temperature *string* precision. Empirically (probe,
# alphamelts2 2.3.1, 2026-07-27): the binary accepts full-precision
# "Initial Temperature: 952.377371" and executes at binary32(T).
# The previous :.1f channel quantized the request to 0.1 C and made the
# isothermal guard unable to distinguish engine disobedience from our own
# serialization (owner repro: 952.377371 → written 952.4 → executed
# 952.400024 → typed executed_temperature_mismatch refusal).
#
# The engine's IEEE-754 binary32 representation determines contract identity.
# Distinct six-decimal inputs that collapse to one
# binary32 bucket (952.377371 / 952.377372 / 952.377380 → 952.3773803710938)
# execute as one setpoint and MUST share one contract T, one cache key, and
# one melts-file string. ``serialize_melts_file_temperature_C`` quantizes to
# binary32 first; the :.6f rendering of that binary32 value is the melts-file
# / MINT/MAXT string and round-trips to the same binary32 when the engine
# parses (asserted in tests).
ALPHAMELTS_MELTS_FILE_TEMPERATURE_DECIMALS = 6


def _format_melts_file_fO2_offset(fO2_offset: float) -> str:
    # The three-decimal system table echo loses precision needed by the gas solve.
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


def temperature_text(contract_C: float) -> str:
    return f'{contract_C:.{ALPHAMELTS_MELTS_FILE_TEMPERATURE_DECIMALS}f}'


def melts_text(
    comp_wt: Mapping[str, float], T_C: float, P_bar: float, *,
    min_wt_pct: float, fO2_path: str | None, fO2_offset: float | None,
) -> str:
    lines = ['Title: regolith_pyrolysis_simulator']
    for oxide, wt in sorted(comp_wt.items()):
        if wt > min_wt_pct:
            lines.append(f'Initial Composition: {oxide} {wt:.4f}')
    contract_T_C = serialize_melts_file_temperature_C(T_C)
    lines.append(f'Initial Temperature: {temperature_text(contract_T_C)}')
    lines.append(f'Initial Pressure: {P_bar:.6g}')
    if (fO2_path is None) != (fO2_offset is None):
        raise ValueError('fO2 path and offset must both be present or absent')
    if fO2_path is not None and fO2_offset is not None:
        lines.append(f'Log fO2 Path: {fO2_path}')
        lines.append(
            f'Log fO2 Offset: {_format_melts_file_fO2_offset(fO2_offset)}'
        )
    return '\n'.join(lines) + '\n'


def cooling_text(stop_T_C: int, step_C: int, pressure_bar: float) -> str:
    return (f'Final Temperature: {stop_T_C}\nIncrement Temperature: {-step_C}\n'
            f'Final Pressure: {pressure_bar}\nIncrement Pressure: 0\n')


def solve_args(executable: str | Path) -> list[str | Path]:
    return [executable, '1']


def run_env(calc_mode: str, delta_C: int, min_C: str, max_C: str) -> dict[str, str]:
    return {
        'ALPHAMELTS_CALC_MODE': calc_mode,
        'ALPHAMELTS_RUN_MODE': 'isobaric',
        'ALPHAMELTS_DELTAT': str(delta_C),
        'ALPHAMELTS_MINT': min_C,
        'ALPHAMELTS_MAXT': max_C,
        'ALPHAMELTS_CELSIUS_OUTPUT': 'true',
    }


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
                try:
                    stdout, stderr = interact(process, time.monotonic() + execution_timeout_s)
                except (BrokenPipeError, EOFError) as exc:
                    # Pipe closure can precede the exit status. Reap before
                    # cleanup can send its own signal and obscure the cause.
                    remaining = max(0.0, deadline - time.monotonic())
                    try:
                        code = process.wait(timeout=min(reap_reserve_s, remaining))
                    except subprocess.TimeoutExpired:
                        code = 0  # Still running: no sign of an end from outside.
                    if code == 0:
                        raise ValueError('interactive process ended prematurely') from exc
                    stdout, stderr = '', ''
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
