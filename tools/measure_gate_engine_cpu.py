#!/usr/bin/env python3
"""Run the freeze-gate recipe set and record CPU samples as JSON Lines.

An alphaMELTS gate step is one interactive menu exchange. Its CPU sample is
the engine process CPU at prompt completion minus the sample at exchange
start. The alphaMELTS path sample is the reaped child CPU delta around the
whole cooling process. MAGEMin warm-call samples come from its subprocess/pool
response; the liquidus-finder aggregate sums those point samples, matching the
aggregate guard's accounting.
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sys
import threading


TEST_NODES = (
    'tests/chemistry/test_condensation_green_pins.py::test_green_full_lunar_capture_pin',
    'tests/chemistry/test_condensation_green_pins.py::test_green_runner_capture_pin',
    'tests/chemistry/test_evaporation_freeze_gate.py::'
    'test_shipped_runner_freeze_gate_curve_outputs_are_pinned',
    'tests/test_runner_smoke.py::test_runner_golden_fixture_matches'
    '[ci_carbonaceous_chondrite_C2B_12h]',
    'tests/test_condensation_extrapolation_honesty.py::'
    'test_predict_flag_rh03_recipe_completes_with_public_flags',
    'tests/test_web_functional_qa.py::test_headless_full_run_ledgers_and_product_story_web',
    'tests/test_web_functional_qa.py::'
    'test_headless_full_run_ledgers_and_product_story_match_runner',
)

# Keep measurement CPU guards far above production so they cannot truncate a
# sample. Wall deadlines remain independent: they still stop a hung call.
MEASUREMENT_CPU_BUDGET_S = 1_000_000.0
MEASUREMENT_WALL_WATCHDOG_S = 1_800.0
MEASURED_CALL_KINDS = (
    ('alphamelts', 'gate_step'),
    ('alphamelts', 'gate_path_aggregate'),
    ('magemin', 'warm_call'),
    ('magemin', 'liquidus_finder_aggregate'),
)
_ABSENT = object()


def _call_with_magemin_wall_watchdog(call):
    """Apply one 1800 s deadline to a MAGEMin subprocess call."""
    import subprocess
    import time

    original_popen = subprocess.Popen
    deadline = time.monotonic() + MEASUREMENT_WALL_WATCHDOG_S

    class WatchdogPopen(original_popen):
        def communicate(self, *args, **kwargs):
            timeout_s = kwargs.get('timeout')
            if timeout_s is not None:
                remaining_s = max(0.0, deadline - time.monotonic())
                kwargs['timeout'] = min(float(timeout_s), remaining_s)
            return super().communicate(*args, **kwargs)

    subprocess.Popen = WatchdogPopen
    try:
        return call()
    finally:
        subprocess.Popen = original_popen


def _measurement_magemin_worker_handler(backend, request, errlog):
    """Keep spawned MAGEMin workers under the same fixed wall deadline."""
    import simulator.melt_backend.magemin as magemin

    original_call = backend._call_magemin_subprocess

    def bounded_call(*args, **kwargs):
        return _call_with_magemin_wall_watchdog(
            lambda: original_call(*args, **kwargs),
        )

    backend._call_magemin_subprocess = bounded_call
    try:
        # The spawned interpreter imports the production handler afresh, so
        # the parent pytest process must pass this top-level wrapper to it.
        return magemin._handle_magemin_subprocess_request(
            backend, request, errlog,
        )
    finally:
        del backend._call_magemin_subprocess


class _GateCpuMeasurements:
    def __init__(self, output: Path) -> None:
        self._stream = output.open('w', encoding='utf-8', buffering=1)
        self._lock = threading.Lock()
        self._current_test: str | None = None
        self._finder_state = threading.local()
        self._originals: list[tuple[object, str, object]] = []
        self._samples: list[dict[str, object]] = []
        self._pool_submit_patches: list[tuple[object, object]] = []
        self._production_budgets: dict[str, float] = {}

    def _write_row(self, row: dict[str, object]) -> None:
        with self._lock:
            self._stream.write(json.dumps(row, sort_keys=True) + '\n')
            self._stream.flush()

    def record(
        self,
        engine: str,
        call_kind: str,
        cpu_s: float | None,
        *,
        context: str | None = None,
    ) -> None:
        if cpu_s is not None:
            try:
                cpu_s = float(cpu_s)
            except (TypeError, ValueError, OverflowError):
                cpu_s = None
            if cpu_s is not None and (not math.isfinite(cpu_s) or cpu_s < 0.0):
                cpu_s = None
        row = {
            'record_type': 'sample',
            'engine': engine,
            'call_kind': call_kind,
            'cpu_s': cpu_s,
            'host': os.uname().nodename,
            'test': self._current_test,
        }
        if context is not None:
            row['context'] = context
        with self._lock:
            self._samples.append(row)
            self._stream.write(json.dumps(row, sort_keys=True) + '\n')
            self._stream.flush()

    def _finder_stack(self) -> list[dict[str, object]]:
        stack = getattr(self._finder_state, 'stack', None)
        if stack is None:
            stack = []
            self._finder_state.stack = stack
        return stack

    def pytest_runtest_setup(self, item) -> None:
        self._current_test = item.nodeid

    def pytest_runtest_teardown(self, item) -> None:
        if self._current_test == item.nodeid:
            self._current_test = None

    def pytest_sessionstart(self, session) -> None:
        import simulator.melt_backend.alphamelts as alphamelts
        import simulator.melt_backend.liquidus as liquidus
        import simulator.melt_backend.magemin as magemin

        self._instrument_alphamelts(alphamelts)
        self._instrument_magemin(magemin, liquidus)
        self._write_row({
            'record_type': 'header',
            'production_cpu_budgets_s': self._production_budgets,
            'measurement_cpu_budgets_s': {
                'alphamelts_gate_step': MEASUREMENT_CPU_BUDGET_S,
                'alphamelts_gate_path_aggregate': MEASUREMENT_CPU_BUDGET_S,
                'magemin_warm_call': MEASUREMENT_CPU_BUDGET_S,
                'magemin_liquidus_finder_aggregate': MEASUREMENT_CPU_BUDGET_S,
            },
            'wall_watchdogs_s': {
                'alphamelts_gate_step_deadline': MEASUREMENT_WALL_WATCHDOG_S,
                'alphamelts_gate_path_deadline': MEASUREMENT_WALL_WATCHDOG_S,
                'magemin_pool_worker_call': MEASUREMENT_WALL_WATCHDOG_S,
                'magemin_subprocess_call': MEASUREMENT_WALL_WATCHDOG_S,
                'magemin_liquidus_finder_call': MEASUREMENT_WALL_WATCHDOG_S,
                'magemin_slot_wait': MEASUREMENT_WALL_WATCHDOG_S,
            },
        })

    def _instrument_alphamelts(self, module) -> None:
        backend_type = module.AlphaMELTSBackend
        self._production_budgets.update({
            'alphamelts_gate_step': float(
                module.ALPHAMELTS_GATE_STEP_CPU_BUDGET_S
            ),
            'alphamelts_gate_path_aggregate': float(
                module.ALPHAMELTS_GATE_PATH_CPU_BUDGET_S
            ),
        })

        # The step guard reads the instance copy _timeout_s; patch both the
        # constructor/initializer copy and the module fallback before tests
        # construct a backend.
        for name, value in (
            ('ALPHAMELTS_DEFAULT_TIMEOUT_S', MEASUREMENT_CPU_BUDGET_S),
            ('ALPHAMELTS_GATE_STEP_CPU_BUDGET_S', MEASUREMENT_CPU_BUDGET_S),
            ('ALPHAMELTS_GATE_STEP_WATCHDOG_S', MEASUREMENT_WALL_WATCHDOG_S),
            ('ALPHAMELTS_GATE_PATH_CPU_BUDGET_S', MEASUREMENT_CPU_BUDGET_S),
            ('ALPHAMELTS_GATE_PATH_WATCHDOG_S', MEASUREMENT_WALL_WATCHDOG_S),
        ):
            self._originals.append((module, name, getattr(module, name)))
            setattr(module, name, value)

        original_gate_path = backend_type.gate_cooling_path
        self._originals.append((
            backend_type, 'gate_cooling_path', original_gate_path,
        ))

        def measured_gate_path(backend, *args, **kwargs):
            # gate_cooling_path reads the per-instance timeout copy directly;
            # override it at that read boundary, including prebuilt instances.
            previous_timeout = backend._timeout_s
            backend._timeout_s = MEASUREMENT_CPU_BUDGET_S
            try:
                return original_gate_path(backend, *args, **kwargs)
            finally:
                backend._timeout_s = previous_timeout

        backend_type.gate_cooling_path = measured_gate_path

        original_run = module._run_alphamelts_subprocess
        self._originals.append((module, '_run_alphamelts_subprocess', original_run))

        def measured_run(*args, **kwargs):
            interact = kwargs.get('interact')
            if not callable(interact):
                return original_run(*args, **kwargs)
            # The production path derives this wall deadline as 10x its CPU
            # budget. Cap gate subprocess calls separately so the lifted CPU
            # budget cannot turn a real hang into an unbounded wait.
            kwargs['timeout'] = min(
                float(kwargs['timeout']), MEASUREMENT_WALL_WATCHDOG_S,
            )

            usage_before = module.resource.getrusage(module.resource.RUSAGE_CHILDREN)
            path_process_ran = False

            def measured_interact(process, deadline):
                nonlocal path_process_ran
                path_process_ran = True
                previous_profile = sys.getprofile()

                def profile(frame, event, arg):
                    if previous_profile is not None:
                        previous_profile(frame, event, arg)
                    if (
                        event == 'return'
                        and frame.f_code.co_name == 'menu'
                        and frame.f_code.co_filename == module.__file__
                        and 'step_cpu_start' in frame.f_locals
                    ):
                        # The completion prompt closes this guarded step; use
                        # the child's CPU counter at that boundary.
                        cpu_started = frame.f_locals.get('step_cpu_start')
                        cpu_finished = module.process_cpu_seconds(process.pid)
                        cpu_s = (
                            None if cpu_started is None or cpu_finished is None
                            else max(0.0, cpu_finished - cpu_started)
                        )
                        self.record('alphamelts', 'gate_step', cpu_s)

                sys.setprofile(profile)
                try:
                    return interact(process, deadline)
                finally:
                    sys.setprofile(previous_profile)

            kwargs['interact'] = measured_interact
            try:
                return original_run(*args, **kwargs)
            finally:
                # The child usage delta includes startup and every menu step,
                # which is the aggregate guarded by the full-path budget.
                if path_process_ran:
                    path_cpu_s = module.reaped_child_cpu_seconds_since(usage_before)
                    self.record('alphamelts', 'gate_path_aggregate', path_cpu_s)

        module._run_alphamelts_subprocess = measured_run

    def _instrument_magemin(self, module, liquidus) -> None:
        backend_type = module.MAGEMinBackend
        self._production_budgets.update({
            'magemin_warm_call': float(module.MAGEMIN_WARM_CALL_CPU_BUDGET_S),
            'magemin_liquidus_finder_aggregate': float(
                module.DEFAULT_LIQUIDUS_FINDER_BUDGET_S
            ),
        })

        # MAGEMin copies these values into _config and then into the spawned
        # worker bootstrap payload; forcing them at initialize covers both
        # the pool call and direct subprocess bridge.
        for name, value in (
            ('MAGEMIN_WARM_CALL_CPU_BUDGET_S', MEASUREMENT_CPU_BUDGET_S),
            ('MAGEMIN_WARM_CALL_WATCHDOG_S', MEASUREMENT_WALL_WATCHDOG_S),
            ('DEFAULT_LIQUIDUS_FINDER_BUDGET_S', MEASUREMENT_CPU_BUDGET_S),
        ):
            self._originals.append((module, name, getattr(module, name)))
            setattr(module, name, value)
        self._originals.append((
            liquidus, 'DEFAULT_LIQUIDUS_FINDER_BUDGET_S',
            liquidus.DEFAULT_LIQUIDUS_FINDER_BUDGET_S,
        ))
        liquidus.DEFAULT_LIQUIDUS_FINDER_BUDGET_S = MEASUREMENT_CPU_BUDGET_S

        original_initialize = backend_type.initialize
        self._originals.append((backend_type, 'initialize', original_initialize))

        def measured_initialize(backend, config=None):
            adjusted = dict(config or {})
            adjusted['warm_call_timeout_s'] = MEASUREMENT_CPU_BUDGET_S
            adjusted['liquidus_finder_budget_s'] = MEASUREMENT_CPU_BUDGET_S
            initialized = original_initialize(backend, adjusted)
            pool = getattr(backend, '_subprocess_pool', None)
            if pool is not None:
                self._cap_pool_submit(pool)
            return initialized

        backend_type.initialize = measured_initialize

        original_equilibrate = backend_type.equilibrate
        original_find = backend_type.find_liquidus_solidus
        self._originals.extend((
            (backend_type, 'equilibrate', original_equilibrate),
            (backend_type, 'find_liquidus_solidus', original_find),
        ))

        def measured_find(backend, *args, **kwargs):
            state: dict[str, object] = {
                'sample_count': 0,
                'cpu_s': 0.0,
                'missing': False,
            }
            stack = self._finder_stack()
            stack.append(state)
            try:
                return original_find(backend, *args, **kwargs)
            finally:
                stack.pop()
                if state['sample_count']:
                    total = None if state['missing'] else float(state['cpu_s'])
                    self.record('magemin', 'liquidus_finder_aggregate', total)

        original_finder = module.find_liquidus_solidus_by_fraction
        self._originals.append((
            module, 'find_liquidus_solidus_by_fraction', original_finder,
        ))

        def measured_finder(*args, **kwargs):
            # The finder argument is a wall watchdog, separate from the
            # backend's aggregate CPU guard stored in _config.
            kwargs['budget_s'] = MEASUREMENT_WALL_WATCHDOG_S
            return original_finder(*args, **kwargs)

        module.find_liquidus_solidus_by_fraction = measured_finder

        original_slot = module._magemin_subprocess_slot
        self._originals.append((module, '_magemin_subprocess_slot', original_slot))

        def measured_slot(timeout_s):
            bounded = (
                None if timeout_s is None else min(
                    float(timeout_s), MEASUREMENT_WALL_WATCHDOG_S,
                )
            )
            return original_slot(bounded)

        module._magemin_subprocess_slot = measured_slot

        original_worker_handler = module._handle_magemin_subprocess_request
        self._originals.append((
            module, '_handle_magemin_subprocess_request', original_worker_handler,
        ))
        module._handle_magemin_subprocess_request = (
            _measurement_magemin_worker_handler
        )

        original_subprocess_call = backend_type._call_magemin_subprocess
        self._originals.append((
            backend_type, '_call_magemin_subprocess', original_subprocess_call,
        ))

        def measured_subprocess_call(backend, *args, **kwargs):
            if not getattr(backend, '_gate_cpu_time_budget', False):
                return original_subprocess_call(backend, *args, **kwargs)
            return _call_with_magemin_wall_watchdog(
                lambda: original_subprocess_call(backend, *args, **kwargs),
            )

        backend_type._call_magemin_subprocess = measured_subprocess_call

        def measured_equilibrate(backend, *args, **kwargs):
            stack = self._finder_stack()
            finder_state = stack[-1] if stack else None
            context = 'liquidus_sample' if finder_state is not None else 'standalone'
            call_kind = 'warm_call'
            try:
                result = original_equilibrate(backend, *args, **kwargs)
            except BaseException as exc:
                cpu_s = getattr(exc, 'cpu_seconds_consumed', None)
                reason = getattr(exc, 'reason', None)
                engine_call_ran = (
                    bool(getattr(backend, '_last_gate_engine_process_ran', False))
                    or cpu_s is not None
                    or exc.__class__.__name__ in {
                        '_GateEngineCpuMeasurementUnavailable',
                        '_GateEngineWatchdogTimeout',
                    }
                    or reason == 'gate_engine_worker_exited'
                )
                if engine_call_ran and getattr(backend, '_gate_cpu_time_budget', False):
                    self.record('magemin', call_kind, cpu_s, context=context)
                    self._add_finder_sample(finder_state, cpu_s)
                raise

            cpu_s = getattr(backend, '_last_gate_engine_cpu_seconds', None)
            engine_call_ran = bool(
                getattr(backend, '_last_gate_engine_process_ran', False)
            )
            if engine_call_ran and getattr(backend, '_gate_cpu_time_budget', False):
                self.record('magemin', call_kind, cpu_s, context=context)
                self._add_finder_sample(finder_state, cpu_s)
            return result

        backend_type.equilibrate = measured_equilibrate
        backend_type.find_liquidus_solidus = measured_find

    def _cap_pool_submit(self, pool) -> None:
        previous = pool.__dict__.get('submit', _ABSENT)
        original_submit = pool.submit

        def bounded_submit(request, *, timeout_s=None):
            if timeout_s is not None:
                timeout_s = min(
                    float(timeout_s), MEASUREMENT_WALL_WATCHDOG_S,
                )
            return original_submit(request, timeout_s=timeout_s)

        pool.submit = bounded_submit
        self._pool_submit_patches.append((pool, previous))

    @staticmethod
    def _add_finder_sample(
        state: dict[str, object] | None,
        cpu_s: float | None,
    ) -> None:
        if state is None:
            return
        state['sample_count'] = int(state['sample_count']) + 1
        if cpu_s is None:
            state['missing'] = True
        else:
            state['cpu_s'] = float(state['cpu_s']) + float(cpu_s)

    def pytest_sessionfinish(self, session, exitstatus) -> None:
        by_call = {
            key: [
                row for row in self._samples
                if (row['engine'], row['call_kind']) == key
            ]
            for key in MEASURED_CALL_KINDS
        }
        for (engine, call_kind), rows in by_call.items():
            measured = sorted(
                float(row['cpu_s']) for row in rows
                if row['cpu_s'] is not None
            )
            maximum = max(measured) if measured else None
            max_row = next((
                row for row in rows
                if maximum is not None and row['cpu_s'] == maximum
            ), None)
            # Nearest-rank p99: rank ceil(0.99*n), converted to a zero-based
            # index, gives a stable observed sample without interpolation.
            p99 = (
                None if not measured
                else measured[max(0, math.ceil(0.99 * len(measured)) - 1)]
            )
            self._write_row({
                'record_type': 'summary',
                'engine': engine,
                'call_kind': call_kind,
                'count': len(rows),
                'measured_count': len(measured),
                'max_cpu_s': maximum,
                'p99_cpu_s': p99,
                'test_for_max': None if max_row is None else max_row['test'],
                'missing_count': len(rows) - len(measured),
            })

        call_budgets = {
            ('alphamelts', 'gate_step'): self._production_budgets[
                'alphamelts_gate_step'
            ],
            ('alphamelts', 'gate_path_aggregate'): self._production_budgets[
                'alphamelts_gate_path_aggregate'
            ],
            ('magemin', 'warm_call'): self._production_budgets[
                'magemin_warm_call'
            ],
            ('magemin', 'liquidus_finder_aggregate'): self._production_budgets[
                'magemin_liquidus_finder_aggregate'
            ],
        }
        for row in self._samples:
            budget_s = call_budgets[(row['engine'], row['call_kind'])]
            if row['cpu_s'] is not None and float(row['cpu_s']) >= budget_s:
                print(
                    'EXCEEDS_PRODUCTION_BUDGET '
                    + json.dumps({
                        'engine': row['engine'],
                        'call_kind': row['call_kind'],
                        'cpu_s': row['cpu_s'],
                        'production_budget_s': budget_s,
                        'test': row['test'],
                    }, sort_keys=True),
                    flush=True,
                )

    def pytest_unconfigure(self, config) -> None:
        for pool, previous in reversed(self._pool_submit_patches):
            if previous is _ABSENT:
                delattr(pool, 'submit')
            else:
                pool.submit = previous
        for target, name, original in reversed(self._originals):
            setattr(target, name, original)
        self._stream.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--output', type=Path, required=True,
        help='JSON Lines destination (place it under the Studio $TMPDIR)',
    )
    parser.add_argument(
        '--collect-only', action='store_true',
        help='register the observer and collect the configured nodes without running tests',
    )
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    args.output.parent.mkdir(parents=True, exist_ok=True)

    import pytest

    observer = _GateCpuMeasurements(args.output)
    # Run serially so the monkeypatched observers and per-test label stay in
    # the pytest process. Collection mode validates plugin registration
    # without running the measurement tests.
    pytest_args = ['-o', 'addopts=']
    if args.collect_only:
        pytest_args.extend(['--collect-only', '-q'])
    else:
        pytest_args.append('--timeout=1800')
    return int(pytest.main(
        [*pytest_args, *TEST_NODES],
        plugins=[observer],
    ))


if __name__ == '__main__':
    raise SystemExit(main())
