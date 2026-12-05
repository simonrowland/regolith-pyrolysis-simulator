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


class _GateCpuMeasurements:
    def __init__(self, output: Path) -> None:
        self._stream = output.open('w', encoding='utf-8', buffering=1)
        self._lock = threading.Lock()
        self._current_test: str | None = None
        self._finder_state = threading.local()
        self._originals: list[tuple[object, str, object]] = []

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
            'engine': engine,
            'call_kind': call_kind,
            'cpu_s': cpu_s,
            'host': os.uname().nodename,
            'test': self._current_test,
        }
        if context is not None:
            row['context'] = context
        with self._lock:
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

    def pytest_sessionstart(self, _session) -> None:
        import simulator.melt_backend.alphamelts as alphamelts
        import simulator.melt_backend.magemin as magemin

        self._instrument_alphamelts(alphamelts)
        self._instrument_magemin(magemin)

    def _instrument_alphamelts(self, module) -> None:
        original_run = module._run_alphamelts_subprocess
        self._originals.append((module, '_run_alphamelts_subprocess', original_run))

        def measured_run(*args, **kwargs):
            interact = kwargs.get('interact')
            if not callable(interact):
                return original_run(*args, **kwargs)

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

    def _instrument_magemin(self, module) -> None:
        backend_type = module.MAGEMinBackend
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

    def pytest_unconfigure(self, _config) -> None:
        for target, name, original in reversed(self._originals):
            setattr(target, name, original)
        self._stream.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--output', type=Path, required=True,
        help='JSON Lines destination (place it under the Studio $TMPDIR)',
    )
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    args.output.parent.mkdir(parents=True, exist_ok=True)

    import pytest

    observer = _GateCpuMeasurements(args.output)
    # Run serially so the monkeypatched observers and per-test label stay in
    # the pytest process. Keep the repository's 1800 s wall safety timeout.
    return int(pytest.main(
        ['-o', 'addopts=', '--timeout=1800', *TEST_NODES],
        plugins=[observer],
    ))


if __name__ == '__main__':
    raise SystemExit(main())
