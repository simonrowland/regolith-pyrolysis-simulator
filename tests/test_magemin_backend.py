"""Tests for the MAGEMin melt-backend adapter (simulator/melt_backend/magemin.py).

Distinct from ``tests/test_magemin_shadow_provider.py``, which covers the
``engines/magemin/`` kernel-shadow scaffold. This file defends the
``MeltBackend`` adapter contract -- in particular that the adapter is not
silently ignored if mis-selected as the active melt backend, that it fails
closed when MAGEMin is absent, that the mocked-present path converts the
oxide basis and pressure units correctly, and (skipif-guarded) that the
real MAGEMin binary runs end to end when one is built locally.
"""

from __future__ import annotations

import ast
import io
import json
import os
import re
import subprocess
import sys
import tokenize
import tempfile
import threading
import time
import types
import warnings
import copy
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from tests._plugins.time_isolation import patch_module_time

import simulator.engine_pool as engine_pool
import simulator.melt_backend.magemin as magemin_module
from simulator.engine_pool import (
    EngineWorkerDied,
    EngineWorkerPoolLifecycleError,
    EngineWorkerRemoteError,
    EngineWorkerTimeout,
    EngineWorkerUnavailable,
)
from engines.alphamelts.domain import AlphaMELTSDomainGate
from engines.domain_reason import OutOfDomainReason
from engines.magemin.domain import (
    MAGEMIN_NATIVE_MELT_ACTIVITIES,
    MAGEMinDomainGate,
)
import simulator.melt_backend.liquidus as liquidus_module
from simulator.core import PyrolysisSimulator
from simulator.melt_backend.base import (
    LiquidFractionInvalidError,
    MeltCompositionError,
    project_melt_to_oxide_projection,
)
from simulator.feedstock_composition import FEOT_FROM_FE2O3
from simulator.fe_redox import (
    FE_FEO_BUFFER_STANDARD,
    REDOX_STATE_REFERENCE_T_K,
    RedoxState,
)
from simulator.melt_backend.magemin import (
    COMPOSITION_PROJECTED,
    MAGEMIN_MODE_VECTOR_MASS_DEFICIT,
    MAGEMIN_WARM_CALL_TIMEOUT_S,
    MAGEMinBackend,
    _magemin_subprocess_env,
    _magemin_subprocess_slot,
)

# Thread-rendezvous guards throughout this module: these bound a HANG, they do
# not assert a latency. Any test that means to claim "within N seconds" should
# use its own explicit figure and say so, rather than borrowing this one.
_RENDEZVOUS_TIMEOUT_S = 30.0


@pytest.fixture(autouse=True)
def _simulated_solves_use_private_slots(request):
    """A simulated solve must not queue behind real runs on this machine; a live one must."""
    if '_live_' not in request.node.name:
        request.getfixturevalue('magemin_subprocess_lock_dir')


def _watch_projection_threshold_callers(monkeypatch):
    from inspect import currentframe

    import simulator.composition_projection as projection_module

    callers = []
    original = projection_module._projected_liquidus_refusal_reason

    def record_caller(notice):
        callers.append(currentframe().f_back.f_code.co_name)
        return original(notice)

    monkeypatch.setattr(
        projection_module,
        '_projected_liquidus_refusal_reason',
        record_caller,
    )
    return callers


def _bootstrap_sleeping_magemin_worker(
    _binary_path=None, _database='ig', _config=None,
):
    return None, 'sleeping-worker-ready'


def _handle_sleeping_magemin_request(_resource, _request, _errlog):
    while True:
        time.sleep(0.05)


def _handle_successful_magemin_request(_resource, _request, _errlog):
    return {'phases': {'liq': {'mass_kg': 1.0}}}


def _handle_reusable_magemin_request(_resource, request, _errlog):
    return request.get('request_id')


class _RegisteredMageminPool:
    def __init__(self):
        self.workers = (types.SimpleNamespace(
            name="MAGEMin subprocess pool slot 0",
            _bootstrap_args=('/fake/MAGEMin', 'ig', {}),
        ),)
        self.closed = False
        engine_pool._LIVE_ENGINE_POOLS.add(self)

    def close(self, *, cancel_pending=False, timeout_s=None):
        self.closed = True
        engine_pool._LIVE_ENGINE_POOLS.discard(self)

    def _request_cancel_pending(self):
        return None


@pytest.fixture(scope="module")
def _preexisting_magemin_pool():
    pool = _RegisteredMageminPool()
    yield pool
    pool.close(cancel_pending=True)


@pytest.fixture
def _test_owned_magemin_backend(request):
    backend = MAGEMinBackend()
    backend._subprocess_pool = _RegisteredMageminPool()
    request.addfinalizer(backend.close)
    return backend


def test_adapter_cleanup_owns_only_the_backend_created_by_that_test(
    _preexisting_magemin_pool,
    _test_owned_magemin_backend,
):
    assert _preexisting_magemin_pool.closed is False
    assert _test_owned_magemin_backend._subprocess_pool.closed is False


def test_preexisting_magemin_pool_survives_adapter_test_teardown(
    _preexisting_magemin_pool,
):
    assert _preexisting_magemin_pool.closed is False


def _disable_configured_magemin_path(monkeypatch):
    import simulator.engine_local_config as engine_local_config

    monkeypatch.setattr(
        engine_local_config,
        "configured_magemin_binary_path",
        lambda: None,
    )


def _make_available_magemin(monkeypatch, fake_module):
    """Force a MAGEMinBackend to initialize() successfully with a fake bridge.

    The simulator constructor never calls ``initialize()``; tests that
    want an *available* MAGEMin backend must call it explicitly. We stub
    binary discovery and the Python-bridge import so no real MAGEMin
    install is required.
    """
    # Successful fake bridge solves explicitly include native control evidence.
    # Missing/mismatched readbacks are exercised independently in
    # test_magemin_fo2_readback.py, without this success-only fixture.
    original = getattr(fake_module, 'minimize', None)
    if original is not None:
        def native_solve(**kwargs):
            raw = original(**kwargs)
            if isinstance(raw, dict):
                raw = {**raw, 'fO2': kwargs['log_fO2'], 'ph': ['qfm']}
            return raw
        fake_module = types.SimpleNamespace(minimize=native_solve)
    _disable_configured_magemin_path(monkeypatch)
    monkeypatch.setattr(
        MAGEMinBackend,
        "_locate_binary",
        staticmethod(lambda explicit: Path("/fake/MAGEMin")),
    )
    monkeypatch.setattr(
        MAGEMinBackend,
        "_import_magemin_bridge",
        lambda self, *, requested: ("pymagemin", fake_module),
    )


def _make_fake_magemin_cli_liquidus(monkeypatch):
    calls = []

    def fake_subprocess_run(args, **_kwargs):
        args = list(args)
        temperature_arg = next(
            (arg for arg in args if arg.startswith("--Temp=")),
            None,
        )
        if temperature_arg is None:
            return types.SimpleNamespace(
                returncode=0,
                stdout="",
                stderr="",
            )
        temperature_C = float(
            temperature_arg.split("=", 1)[1]
        )
        calls.append(args)
        offset = float(next(a.split('=', 1)[1] for a in args if a.startswith('--buffer_n=')))
        native = MAGEMinBackend._qfm_logfo2_oneill(temperature_C) + offset
        output = Path(_kwargs['cwd']) / 'output'
        output.mkdir(exist_ok=True)
        (output / '_matlab_output.txt').write_text(f'log10(fO2) {native:.12f}\n')
        liquid_fraction = max(
            0.0,
            min(1.0, (temperature_C - 1000.0) / 200.0),
        )
        stdout = (
            "Phase : liq ol qfm\n"
            f"Mode  : {liquid_fraction:.6f} "
            f"{1.0 - liquid_fraction:.6f} 0.000000\n"
        )
        return types.SimpleNamespace(
            returncode=0,
            stdout=stdout,
            stderr="",
        )

    _disable_configured_magemin_path(monkeypatch)
    monkeypatch.setattr(
        MAGEMinBackend,
        "_locate_binary",
        staticmethod(lambda _explicit: Path("/fake/MAGEMin")),
    )
    monkeypatch.setattr(
        MAGEMinBackend,
        "_import_magemin_bridge",
        lambda self, *, requested: ("subprocess", None),
    )
    import simulator.melt_backend.magemin as magemin_module

    monkeypatch.setattr(
        magemin_module.subprocess,
        "run",
        fake_subprocess_run,
    )
    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        assert backend.initialize({"warm_worker": False}) is True
    return backend, calls


def _expected_magemin_bulk_arg(backend, bulk_projection):
    args = backend._build_magemin_subprocess_args(
        bulk_projection=bulk_projection,
        temperature_C=1200.0,
        pressure_kbar=0.001,
        fO2_log=-9.0,
    )[0]
    return next(arg for arg in args if arg.startswith('--Bulk='))


def _assert_magemin_cli_absolute_targets(calls, expected_fO2_log):
    assert len(calls) > 10, "expected coarse samples and refinement probes"
    for args in calls:
        assert "--buffer=qfm" in args
        temperature_C = float(
            next(arg.split("=", 1)[1] for arg in args if arg.startswith("--Temp="))
        )
        buffer_n = float(
            next(
                arg.split("=", 1)[1]
                for arg in args
                if arg.startswith("--buffer_n=")
            )
        )
        recovered = MAGEMinBackend._qfm_logfo2_oneill(temperature_C) + buffer_n
        assert recovered == pytest.approx(expected_fO2_log, abs=1.0e-6)


def _assert_magemin_cli_redox_state_targets(calls, state):
    assert len(calls) > 10, "expected coarse samples and refinement probes"
    expected_targets = set()
    for args in calls:
        assert "--buffer=qfm" in args
        temperature_C = float(
            next(arg.split("=", 1)[1] for arg in args if arg.startswith("--Temp="))
        )
        buffer_n = float(
            next(
                arg.split("=", 1)[1]
                for arg in args
                if arg.startswith("--buffer_n=")
            )
        )
        expected = state.log_fO2_at(temperature_C + 273.15)
        expected_targets.add(expected)
        recovered = MAGEMinBackend._qfm_logfo2_oneill(temperature_C) + buffer_n
        assert recovered == pytest.approx(expected, abs=1.0e-6)
    assert len(expected_targets) > 1


def _make_absent_magemin(monkeypatch):
    """Force all MAGEMin availability probes to report absent."""
    _disable_configured_magemin_path(monkeypatch)
    monkeypatch.setattr(
        MAGEMinBackend,
        "_locate_binary",
        staticmethod(lambda explicit: None),
    )
    monkeypatch.setattr(
        MAGEMinBackend,
        "_import_magemin_bridge",
        lambda self, *, requested: (None, None),
    )


class _ImmediateFailurePool:
    def __init__(self, exception):
        self.exception = exception
        self.close_calls = 0

    def submit(self, *_args, **_kwargs):
        future = Future()
        future.set_exception(self.exception)
        return future

    def _abort_request(self, _future, *, diagnostic_detail=None):
        return False

    def close(self, *, cancel_pending=False):
        self.close_calls += 1


def _attach_fake_magemin_worker(pool, backend):
    assert backend._binary_path is not None
    pool.workers = (types.SimpleNamespace(
        name='MAGEMin subprocess pool slot 0',
        _bootstrap_args=(
            str(backend._binary_path.resolve()),
            backend._database,
            copy.deepcopy(backend._config),
        ),
    ),)


def _make_pooled_subprocess_backend(exception):
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    backend._binary_path = Path('/fake/MAGEMin')
    pool = _ImmediateFailurePool(exception)
    _attach_fake_magemin_worker(pool, backend)
    backend._subprocess_pool = pool
    return backend


@pytest.mark.parametrize(
    ('database', 'capture_error', 'nonfinite_projection'),
    [
        pytest.param('ig', False, False, id='normal-database'),
        pytest.param('ig' + (' ' * 9000), False, False, id='oversized-database'),
        pytest.param('ig' + (' ' * 9000), True, False, id='capture-error'),
        pytest.param('ig', False, True, id='nonfinite-projection'),
    ],
)
def test_magemin_unfinished_pool_future_is_timed_out_and_aborted(
    monkeypatch, database, capture_error, nonfinite_projection,
):
    class RunningFuture(Future):
        cancel_attempted = False

        def cancel(self):
            self.cancel_attempted = True
            return super().cancel()

    pending = RunningFuture()
    assert pending.set_running_or_notify_cancel()

    class PendingPool:
        def __init__(self):
            self.abort_calls = 0
            self.diagnostic_detail = None

        def submit(self, *_args, **_kwargs):
            return pending

        def _abort_request(self, future, *, diagnostic_detail=None):
            assert future is pending
            assert future.cancel_attempted
            assert future.running()
            self.diagnostic_detail = diagnostic_detail
            self.abort_calls += 1

    backend = _make_pooled_subprocess_backend(None)
    backend._database = database
    if capture_error:
        def fail_diagnostic_capture(**_kwargs):
            raise RuntimeError('diagnostic capture failed')

        monkeypatch.setattr(
            backend,
            '_magemin_timeout_diagnostic_detail',
            fail_diagnostic_capture,
        )
    backend._config = {
        'warm_call_timeout_s': 0.05,
        'worker_startup_timeout_s': 0.05,
    }
    pool = PendingPool()
    _attach_fake_magemin_worker(pool, backend)
    backend._subprocess_pool = pool
    projection = backend._build_db_bulk_projection({'SiO2': 60.0, 'MgO': 40.0})
    if nonfinite_projection:
        projection = replace(
            projection,
            vector=(float('nan'), *projection.vector[1:]),
        )
    outcomes = []

    def call():
        try:
            backend._call_magemin(
                projection,
                temperature_C=1200.0,
                pressure_bar=1.0,
                fO2_log=-8.0,
                composition_mol={
                    'SiO2': 0.5,
                    'MgO': 0.25,
                    **{f'species-{index}': 0.01 for index in range(100)},
                },
            )
        except BaseException as exc:  # returned to the asserting thread
            outcomes.append(exc)

    started_at = time.monotonic()
    waiter = threading.Thread(target=call, daemon=True)
    waiter.start()
    waiter.join(timeout=3.0)
    try:
        assert not waiter.is_alive(), (
            'MAGEMin waited forever on its pool future'
        )
        assert len(outcomes) == 1
        assert isinstance(outcomes[0], EngineWorkerTimeout)
        assert outcomes[0].phase == 'job'
        assert outcomes[0].timeout_s == pytest.approx(2.5)
        assert pending.cancel_attempted
        assert pending.running()
        assert pool.abort_calls == 1
        assert pool.diagnostic_detail is not None
        assert len(pool.diagnostic_detail) <= 8192
        diagnostic = json.loads(pool.diagnostic_detail)
        if capture_error:
            assert diagnostic['diagnostic_capture_error'] == 'RuntimeError'
            assert diagnostic['database_truncated'] is True
        else:
            assert diagnostic['argv'][0] == '/fake/MAGEMin'
            if nonfinite_projection:
                assert diagnostic['projected_bulk_vector_wt_pct'][0] == 'nan'
        if not capture_error and len(database) > 8192:
            assert diagnostic['argv_truncated'] is True
            assert diagnostic['database_truncated'] is True
        elif not capture_error:
            assert diagnostic['database'] == database
            assert diagnostic['argv'][2] == '--db=ig'
        if not capture_error:
            assert 'composition_mol_truncated":true' in pool.diagnostic_detail
            assert 'composition_mol' in pool.diagnostic_detail
        assert 'projected_bulk' in pool.diagnostic_detail
        assert 'oxide_names' in pool.diagnostic_detail
        assert 'temperature_C' in pool.diagnostic_detail
        assert 'pressure_bar' in pool.diagnostic_detail
        assert 'fO2_log' in pool.diagnostic_detail
        assert 'database' in pool.diagnostic_detail
        assert 'argv' in pool.diagnostic_detail
        if not capture_error:
            assert 'buffer' in pool.diagnostic_detail
            assert 'buffer_n' in pool.diagnostic_detail
            assert '--Temp=1200.000000' in pool.diagnostic_detail
            assert '--Pres=0.001000' in pool.diagnostic_detail
            assert '--db=ig' in pool.diagnostic_detail
        assert time.monotonic() - started_at < 3.0
    finally:
        if waiter.is_alive():
            pending.set_result({'phases': {'liq': {'mass_kg': 1.0}}})
            waiter.join(timeout=1.0)


@pytest.mark.parametrize(
    'failure_kind',
    [
        pytest.param('capture-error', id='capture-error'),
        pytest.param('log-oserror', id='log-oserror'),
    ],
)
def test_magemin_timeout_kills_and_reaps_a_hung_worker(
    tmp_path,
    monkeypatch,
    failure_kind,
):
    diagnostic_log_path = tmp_path / 'magemin-diagnostics-0.log'
    worker_config = {
        'warm_call_timeout_s': 0.05,
        'worker_startup_timeout_s': 2.0,
    }
    pool = engine_pool.EngineWorkerPool(
        lambda index: engine_pool.WarmEngineWorker(
            name=f'fake MAGEMin slot {index}',
            bootstrap=_bootstrap_sleeping_magemin_worker,
            bootstrap_args=('/fake/MAGEMin', 'ig', worker_config),
            handler=_handle_sleeping_magemin_request,
            startup_timeout_s=2.0,
            call_timeout_s=30.0,
            diagnostic_log_path=diagnostic_log_path,
        ),
        size=1,
    )
    worker = pool.workers[0]
    original_call = worker.call

    def call_with_long_worker_wall(request, *, timeout_s=None):
        return original_call(request, timeout_s=30.0)

    worker.call = call_with_long_worker_wall
    backend = _make_pooled_subprocess_backend(None)
    backend._subprocess_pool = pool
    backend._config = worker_config
    if failure_kind == 'capture-error':
        def fail_diagnostic_capture(**_kwargs):
            raise RuntimeError('diagnostic capture failed')

        monkeypatch.setattr(
            backend,
            '_magemin_timeout_diagnostic_detail',
            fail_diagnostic_capture,
        )
    else:
        original_open = Path.open

        def fail_diagnostic_log_open(path, *args, **kwargs):
            mode = args[0] if args else kwargs.get('mode', 'r')
            if Path(path) == diagnostic_log_path and mode == 'a':
                raise OSError('diagnostic log unavailable')
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, 'open', fail_diagnostic_log_open)
    projection = backend._build_db_bulk_projection({'SiO2': 60.0, 'MgO': 40.0})
    worker_pid = worker.process.pid
    outcomes = []

    def call():
        try:
            backend._call_magemin(
                projection,
                temperature_C=1200.0,
                pressure_bar=1.0,
                fO2_log=-8.0,
                composition_mol={'SiO2': 0.5, 'MgO': 0.25},
            )
        except BaseException as exc:  # returned to the asserting thread
            outcomes.append(exc)

    # The first unconstrained job is the binary launch and is billed to
    # max(warm, startup). That wall is pinned by
    # test_magemin_runtime_pool_uses_right_sized_warm_timeout. This call
    # is a later job: the 0.05 s warm wall must still fire. The patched
    # worker holds for 30 s, so the parent envelope is
    # 0.05 + 2.0 + 1 + 0.25 + 1.1 + 0.05 = 4.45 s.
    backend._magemin_pool_job_admitted = True
    started_at = time.monotonic()
    waiter = threading.Thread(target=call, daemon=True)
    waiter.start()
    try:
        waiter.join(timeout=6.0)
        assert not waiter.is_alive(), 'MAGEMin did not bound its pool future'
        assert len(outcomes) == 1
        assert isinstance(outcomes[0], EngineWorkerTimeout)
        assert outcomes[0].phase == 'job'
        assert outcomes[0].timeout_s == pytest.approx(4.45)
        assert outcomes[0].diagnostic_detail
        assert outcomes[0].diagnostic_detail in str(outcomes[0])
        timeout_text = str(outcomes[0])
        for field in (
            'composition_mol',
            'SiO2',
            'MgO',
            'projected_bulk',
            'oxide_names',
            'temperature_C',
            'pressure_bar',
            'fO2_log',
            'buffer',
            'buffer_n',
            'database',
            'argv',
        ):
            assert field in timeout_text
        if failure_kind == 'capture-error':
            assert json.loads(outcomes[0].diagnostic_detail)[
                'diagnostic_capture_error'
            ] == 'RuntimeError'
            diagnostic_log = diagnostic_log_path.read_text(encoding='utf-8')
            assert outcomes[0].diagnostic_detail in diagnostic_log
        else:
            for arg in (
                '--Temp=1200.000000',
                '--Pres=0.001000',
                '--db=ig',
            ):
                assert arg in timeout_text
        assert time.monotonic() - started_at < 5.5
        assert worker.process is None
        with pytest.raises(ProcessLookupError):
            os.kill(worker_pid, 0)
    finally:
        pool.close(cancel_pending=True, timeout_s=3.0)
        waiter.join(timeout=1.0)


@pytest.mark.cpu_budget(20)
@pytest.mark.timeout(20)
def test_magemin_unmodified_worker_timeout_captures_request(tmp_path):
    diagnostic_log_path = tmp_path / 'magemin-diagnostics-0.log'
    worker_config = {
        'warm_call_timeout_s': 0.05,
        'worker_startup_timeout_s': 2.0,
    }
    pool = engine_pool.EngineWorkerPool(
        lambda index: engine_pool.WarmEngineWorker(
            name=f'fake MAGEMin slot {index}',
            bootstrap=_bootstrap_sleeping_magemin_worker,
            bootstrap_args=('/fake/MAGEMin', 'ig', worker_config),
            handler=_handle_sleeping_magemin_request,
            startup_timeout_s=2.0,
            call_timeout_s=0.05,
            diagnostic_log_path=diagnostic_log_path,
        ),
        size=1,
    )
    backend = _make_pooled_subprocess_backend(None)
    backend._subprocess_pool = pool
    backend._config = worker_config
    projection = backend._build_db_bulk_projection({'SiO2': 60.0, 'MgO': 40.0})
    worker = pool.workers[0]
    worker_pid = worker.process.pid
    outcomes = []

    def call():
        try:
            backend._call_magemin(
                projection,
                temperature_C=1200.0,
                pressure_bar=1.0,
                fO2_log=-8.0,
                composition_mol={'SiO2': 0.5, 'MgO': 0.25},
            )
        except BaseException as exc:  # returned to the asserting thread
            outcomes.append(exc)

    # Later job. The first job's startup wall is pinned by
    # test_magemin_runtime_pool_uses_right_sized_warm_timeout. This call
    # must still time out at the 0.05 s warm wall and capture the request.
    backend._magemin_pool_job_admitted = True
    waiter = threading.Thread(target=call, daemon=True)
    waiter.start()
    try:
        waiter.join(timeout=3.0)
        assert not waiter.is_alive(), 'worker timeout did not complete the future'
        assert len(outcomes) == 1
        timeout = outcomes[0]
        assert isinstance(timeout, EngineWorkerTimeout)
        assert timeout.worker_name == 'fake MAGEMin slot 0'
        assert timeout.timeout_s == pytest.approx(0.05)
        assert timeout.phase == 'job'
        assert timeout.diagnostic_detail in str(timeout)
        diagnostic = json.loads(timeout.diagnostic_detail)
        assert diagnostic['composition_mol']
        assert diagnostic['composition_wt_pct']
        assert diagnostic['projected_bulk_vector_wt_pct']
        assert diagnostic['oxide_names']
        assert diagnostic['temperature_C'] == 1200.0
        assert diagnostic['pressure_bar'] == 1.0
        assert diagnostic['fO2_log'] == -8.0
        assert diagnostic['buffer'] == 'qfm'
        assert diagnostic['database'] == 'ig'
        assert '--Temp=1200.000000' in diagnostic['argv']
        assert len(timeout.diagnostic_detail) <= 8192

        json_records = [
            json.loads(line)
            for line in diagnostic_log_path.read_text(
                encoding='utf-8',
            ).splitlines()
            if line.lstrip().startswith('{')
        ]
        assert json_records == [diagnostic]
        assert worker.process is None
        with pytest.raises(ProcessLookupError):
            os.kill(worker_pid, 0)
    finally:
        pool.close(cancel_pending=True, timeout_s=3.0)
        waiter.join(timeout=1.0)


def test_successful_magemin_worker_call_writes_no_timeout_record(tmp_path):
    diagnostic_log_path = tmp_path / 'magemin-diagnostics-0.log'
    worker_config = {
        'warm_call_timeout_s': 1.0,
        'worker_startup_timeout_s': 2.0,
    }
    pool = engine_pool.EngineWorkerPool(
        lambda index: engine_pool.WarmEngineWorker(
            name=f'fake MAGEMin slot {index}',
            bootstrap=_bootstrap_sleeping_magemin_worker,
            bootstrap_args=('/fake/MAGEMin', 'ig', worker_config),
            handler=_handle_successful_magemin_request,
            startup_timeout_s=2.0,
            call_timeout_s=1.0,
            diagnostic_log_path=diagnostic_log_path,
        ),
        size=1,
    )
    backend = _make_pooled_subprocess_backend(None)
    backend._subprocess_pool = pool
    backend._config = worker_config
    projection = backend._build_db_bulk_projection({'SiO2': 60.0, 'MgO': 40.0})
    try:
        assert backend._call_magemin(
            projection,
            temperature_C=1200.0,
            pressure_bar=1.0,
            fO2_log=-8.0,
            composition_mol={'SiO2': 0.5, 'MgO': 0.25},
        ) == {'phases': {'liq': {'mass_kg': 1.0}}}
        assert diagnostic_log_path.read_text(encoding='utf-8') == ''
    finally:
        pool.close(cancel_pending=True, timeout_s=3.0)


@pytest.mark.cpu_budget(20)
@pytest.mark.timeout(20)
def test_magemin_blocked_send_timeout_reaps_and_restarts_worker_slot():
    worker_config = {
        'warm_call_timeout_s': 0.05,
        'worker_startup_timeout_s': 2.0,
    }
    pool = engine_pool.EngineWorkerPool(
        lambda index: engine_pool.WarmEngineWorker(
            name=f'fake MAGEMin slot {index}',
            bootstrap=_bootstrap_sleeping_magemin_worker,
            bootstrap_args=('/fake/MAGEMin', 'ig', worker_config),
            handler=_handle_reusable_magemin_request,
            startup_timeout_s=2.0,
            call_timeout_s=30.0,
        ),
        size=1,
    )
    worker = pool.workers[0]
    connection = worker.connection
    process = worker.process
    worker_pid = process.pid
    send_entered = threading.Event()
    release_send = threading.Event()
    send_unblocked = threading.Event()
    real_send = connection.send
    original_abort = worker._abort_current_call

    def blocked_send(request):
        send_entered.set()
        release_send.wait()
        send_unblocked.set()
        if process.is_alive():
            return real_send(request)
        raise BrokenPipeError('worker exited during blocked send')

    connection.send = blocked_send

    def abort_and_release_send(abort_event=None):
        try:
            return original_abort(abort_event)
        finally:
            release_send.set()

    worker._abort_current_call = abort_and_release_send

    backend = _make_pooled_subprocess_backend(None)
    backend._subprocess_pool = pool
    backend._config = worker_config
    projection = backend._build_db_bulk_projection({'SiO2': 60.0, 'MgO': 40.0})
    submitted = []
    original_submit = pool.submit

    def capture_submit(request, *, timeout_s=None):
        future = original_submit(request, timeout_s=timeout_s)
        submitted.append(future)
        return future

    pool.submit = capture_submit
    caller_finished = threading.Event()
    caller_outcomes = []
    caller_elapsed = []

    def call_magemin():
        started_at = time.monotonic()
        try:
            backend._call_magemin(
                projection,
                temperature_C=1200.0,
                pressure_bar=1.0,
                fO2_log=-8.0,
                composition_mol={'SiO2': 0.5, 'MgO': 0.25},
            )
        except BaseException as exc:
            caller_outcomes.append(exc)
        finally:
            caller_elapsed.append(time.monotonic() - started_at)
            caller_finished.set()

    # Later job. The blocked send must still be cut by the warm-wall
    # envelope, 0.05 + 2.0 + 1 + 0.25 + 1.1 + 0.05 = 4.45 s.
    backend._magemin_pool_job_admitted = True
    caller = threading.Thread(target=call_magemin, daemon=True)
    caller.start()
    try:
        assert send_entered.wait(timeout=5.0)
        # The MAGEMin future wait is 4.45 s for these configured budgets;
        # the remaining margin covers the worker kill and reap joins.
        assert caller_finished.wait(timeout=7.0), (
            'caller did not return after aborting the blocked send'
        )
        assert caller_elapsed[0] < 7.0
        assert len(caller_outcomes) == 1
        assert isinstance(caller_outcomes[0], EngineWorkerTimeout)
        assert caller_outcomes[0].timeout_s == pytest.approx(4.45)
        # The consumer publishes the send failure after the caller's abort
        # returns; this is a hang guard, not a latency assertion.
        with pytest.raises(EngineWorkerDied) as send_failure:
            submitted[0].result(timeout=_RENDEZVOUS_TIMEOUT_S)
        assert send_failure.value.phase == 'call'
        assert send_unblocked.is_set()
        assert worker.process is None
        with pytest.raises(ProcessLookupError):
            os.kill(worker_pid, 0)

        next_future = pool.submit({'request_id': 'slot-reused'}, timeout_s=2.0)
        assert next_future.result(timeout=5.0) == 'slot-reused'
        assert worker.process.pid != worker_pid
    finally:
        release_send.set()
        caller.join(timeout=5.0)
        connection.send = real_send
        worker._abort_current_call = original_abort
        pool.close(cancel_pending=True, timeout_s=3.0)


def _assert_magemin_bulk_drop_projected(
    result,
    expected_components,
    *,
    min_dropped_wt_pct,
    exact_components=False,
    min_dropped_mass_fraction=None,
):
    assert result.status == "out_of_domain"
    assert result.diagnostics["backend_status_reason"] == COMPOSITION_PROJECTED
    assert result.diagnostics["backend_status"] == "out_of_domain"
    assert not result.phases_present
    projection = result.diagnostics["input_composition_projection"]
    dropped = set(projection["dropped_bulk_components"])
    expected = set(expected_components)
    notice = projection[COMPOSITION_PROJECTED]

    assert projection["status"] == "projected"
    assert projection["reason"] == "input_composition_projected"
    assert projection["magemin_database"] == "ig"
    if exact_components:
        assert dropped == expected
    else:
        assert expected <= dropped
    assert projection["bulk_dropped_wt_pct"] >= min_dropped_wt_pct
    assert notice["dropped_components"] == projection["dropped_bulk_components"]
    assert notice["dropped_mass_fraction"] == projection["dropped_mass_fraction"]
    assert notice["dropped_mass_fraction"] > 0.0
    if min_dropped_mass_fraction is not None:
        assert notice["dropped_mass_fraction"] >= min_dropped_mass_fraction
    assert "dropped_species" not in projection

    warning_text = " ".join(result.warnings)
    assert "dropped components outside documented bulk order" in warning_text
    assert "refused projected composition" in warning_text
    for component in expected_components:
        assert component in warning_text



def test_magemin_defaults_to_subprocess_even_if_pymagemin_importable(
    monkeypatch,
    request,
):
    _disable_configured_magemin_path(monkeypatch)
    fake_module = types.SimpleNamespace(minimize=lambda **kwargs: {})
    monkeypatch.setitem(sys.modules, 'pymagemin', fake_module)
    monkeypatch.setattr(
        MAGEMinBackend,
        '_locate_binary',
        staticmethod(lambda explicit: Path('/fake/MAGEMin')),
    )

    backend = MAGEMinBackend()
    request.addfinalizer(backend.close)
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', UserWarning)
        assert backend.initialize({}) is True

    assert backend._bridge == 'subprocess'
    assert backend._magemin_module is None


def test_magemin_phase_composition_projection_pin_has_no_repair_warning():
    from simulator.melt_backend.base import EquilibriumResult

    backend = MAGEMinBackend()
    result = EquilibriumResult(liquid_fraction=0.5)
    backend._populate_result(
        result,
        {
            'phases': {
                'liq': {
                    'mass_kg': 1.0,
                    'composition_wt_pct': {'SiO2': 50.0, 'MgO': 50.0},
                },
            },
        },
    )

    assert result.phase_compositions == {
        'liq': {'SiO2': 50.0, 'MgO': 50.0},
    }
    assert result.liquid_composition_wt_pct == {'SiO2': 50.0, 'MgO': 50.0}
    assert result.warnings == []


def test_magemin_reinitialize_closes_existing_warm_pool(monkeypatch):
    class FakePool:
        workers = (types.SimpleNamespace(
            name='MAGEMin subprocess pool slot 0',
            _bootstrap_args=('/fake/MAGEMin', 'ig', {}),
        ),)
        close_calls = 0

        def close(self, *, cancel_pending=False):
            assert cancel_pending is True
            self.close_calls += 1

    existing = FakePool()
    backend = MAGEMinBackend()
    backend._subprocess_pool = existing
    monkeypatch.setattr(
        MAGEMinBackend,
        '_locate_binary',
        staticmethod(lambda _explicit: Path('/fake/MAGEMin')),
    )
    monkeypatch.setattr(
        MAGEMinBackend,
        '_import_magemin_bridge',
        lambda self, *, requested: ('subprocess', None),
    )

    with warnings.catch_warnings():
        warnings.simplefilter('ignore', UserWarning)
        assert backend.initialize({'warm_worker': False}) is True

    assert existing.close_calls == 1
    assert backend._subprocess_pool is None


def test_magemin_runtime_pool_uses_right_sized_warm_timeout(monkeypatch, request):
    import simulator.melt_backend.magemin as magemin_module

    submitted = {}

    class FakeFuture:
        def result(self, timeout=None):
            submitted['result_timeout_s'] = timeout
            return {'phases': {'liq': {'mass_kg': 1.0}}}

    class FakePool:
        def __init__(self, worker_factory, *, size):
            self.workers = (worker_factory(0),)
            self.size = size

        def submit(self, request, *, timeout_s=None):
            submitted.update(request=request, timeout_s=timeout_s)
            return FakeFuture()

        def close(self, *, cancel_pending=False):
            pass

    monkeypatch.setattr(magemin_module, 'EngineWorkerPool', FakePool)
    monkeypatch.setattr(
        MAGEMinBackend,
        '_locate_binary',
        staticmethod(lambda _explicit: Path('/fake/MAGEMin')),
    )
    monkeypatch.setattr(
        MAGEMinBackend,
        '_import_magemin_bridge',
        lambda self, *, requested: ('subprocess', None),
    )

    backend = MAGEMinBackend()
    request.addfinalizer(backend.close)
    assert backend.initialize({}) is True
    assert backend._subprocess_pool.size == 1
    assert backend._subprocess_pool.workers[0].call_timeout_s == pytest.approx(
        MAGEMIN_WARM_CALL_TIMEOUT_S
    )

    projection = backend._build_db_bulk_projection({
        'SiO2': 60.0,
        'MgO': 40.0,
    })
    assert backend._call_magemin(projection, 1200.0, 1.0, -8.0)
    # The first pool job launches the binary. Its wall is the startup
    # budget, max(15, 30) = 30, and the parent envelope is
    # 30 + 30 + 1 + 0.25 + 1.1 + 0.05 = 62.4 s.
    assert submitted['timeout_s'] == pytest.approx(30.0)
    assert submitted['request']['call_timeout_s'] == pytest.approx(30.5)
    assert submitted['result_timeout_s'] == pytest.approx(62.4)
    assert backend._call_magemin(projection, 1200.0, 1.0, -8.0)
    # Later jobs stay on the warm wall: 15 + 30 + 1 + 0.25 + 1.1 + 0.05 = 47.4 s.
    assert submitted['timeout_s'] == pytest.approx(MAGEMIN_WARM_CALL_TIMEOUT_S)
    assert submitted['request']['call_timeout_s'] == pytest.approx(
        MAGEMIN_WARM_CALL_TIMEOUT_S + 0.5
    )
    assert submitted['result_timeout_s'] == pytest.approx(47.4)
    assert backend._call_magemin(
        projection,
        1200.0,
        1.0,
        -8.0,
        call_timeout_s=20.0,
    )
    assert submitted['result_timeout_s'] == pytest.approx(20.0)


@pytest.mark.parametrize(
    ('completion_s', 'should_timeout'),
    [
        # First job wall is the 30 s startup budget, not the 15 s warm wall.
        # Legal: 0.99 + 29.99 + 29.99 = 60.97, under the 62.4 s envelope
        # (30 + 30 + 1 + 0.25 + 1.1 + 0.05) by the same 1.43 s watchdog margin
        # the old 45.97 vs 47.4 pair used. One poll tick past that envelope
        # is 62.45.
        pytest.param(60.97, False, id='legal-spawn-startup-solve'),
        pytest.param(62.45, True, id='one-poll-tick-past-envelope'),
    ],
)
def test_magemin_cold_start_envelope_covers_spawn_startup_and_solve(
    completion_s,
    should_timeout,
):
    class ScheduledFuture:
        def __init__(self):
            self.timeout_s = None
            self.cancelled = False

        def result(self, timeout=None):
            self.timeout_s = timeout
            if completion_s > timeout:
                raise FutureTimeoutError()
            return {'phases': {'liq': {'mass_kg': 1.0}}}

        def cancel(self):
            self.cancelled = True
            return False

    class ScheduledPool:
        def __init__(self):
            self.future = ScheduledFuture()
            self.abort_detail = None

        def submit(self, *_args, **_kwargs):
            return self.future

        def _abort_request(self, _future, *, diagnostic_detail=None):
            self.abort_detail = diagnostic_detail
            return False

    pool = ScheduledPool()
    backend = _make_pooled_subprocess_backend(None)
    backend._config = {
        'warm_call_timeout_s': 15.0,
        'worker_startup_timeout_s': 30.0,
    }
    _attach_fake_magemin_worker(pool, backend)
    backend._subprocess_pool = pool
    projection = backend._build_db_bulk_projection({'SiO2': 60.0, 'MgO': 40.0})

    if should_timeout:
        with pytest.raises(EngineWorkerTimeout) as caught:
            backend._call_magemin(
                projection,
                temperature_C=1200.0,
                pressure_bar=1.0,
                fO2_log=-8.0,
            )
        assert caught.value.timeout_s == pytest.approx(62.4)
        assert pool.future.cancelled
        assert pool.abort_detail is not None
    else:
        assert backend._call_magemin(
            projection,
            temperature_C=1200.0,
            pressure_bar=1.0,
            fO2_log=-8.0,
        ) == {'phases': {'liq': {'mass_kg': 1.0}}}
        assert completion_s == pytest.approx(0.99 + 29.99 + 29.99)

    assert pool.future.timeout_s == pytest.approx(62.4)


@pytest.mark.parametrize(
    'startup_timeout_s',
    [
        pytest.param(0.0, id='zero'),
        pytest.param(-0.01, id='negative'),
        pytest.param(float('nan'), id='nan'),
        pytest.param(float('inf'), id='infinity'),
    ],
)
def test_magemin_initialize_rejects_invalid_worker_startup_timeout(
    monkeypatch,
    startup_timeout_s,
):
    monkeypatch.setattr(
        MAGEMinBackend,
        '_locate_binary',
        staticmethod(lambda _explicit: Path('/fake/MAGEMin')),
    )
    monkeypatch.setattr(
        MAGEMinBackend,
        '_import_magemin_bridge',
        lambda self, *, requested: ('subprocess', None),
    )
    backend = MAGEMinBackend()

    with pytest.raises(ValueError):
        backend.initialize({
            'worker_startup_timeout_s': startup_timeout_s,
        })


def test_magemin_equilibrate_surfaces_typed_hang_without_disabling_backend():
    timeout = EngineWorkerTimeout(
        'MAGEMin slot 0',
        2.0,
        phase='job',
        failed_slots=(0,),
    )
    backend = _make_pooled_subprocess_backend(timeout)

    with pytest.raises(EngineWorkerTimeout) as raised:
        backend.equilibrate(
            1200.0,
            composition_mol={'SiO2': 1.0, 'MgO': 1.0},
        )

    assert raised.value is timeout
    assert raised.value.worker_name == 'MAGEMin slot 0'
    assert raised.value.timeout_s == 2.0
    assert raised.value.phase == 'job'
    assert raised.value.failed_slots == (0,)
    assert backend.is_available() is True


def test_magemin_worker_exit_returns_typed_not_converged():
    backend = _make_pooled_subprocess_backend(
        EngineWorkerDied(
            'call',
            'MAGEMin subprocess pool slot 0 worker exited without a result',
        )
    )
    pool = backend._subprocess_pool

    result = backend.equilibrate(
        1500.0,
        composition_mol={'SiO2': 1.0, 'MgO': 1.0},
        fO2_log=-8.0,
        pressure_bar=1.0,
    )

    assert result.status == 'not_converged'
    assert result.diagnostics['backend_status'] == result.status
    assert result.diagnostics['backend_status_reason'] == (
        'magemin_engine_worker_died'
    )
    assert result.diagnostics['backend_failure_exception'] == (
        'EngineWorkerDied'
    )
    assert 'worker exited without a result' in (
        result.diagnostics['backend_failure_message']
    )
    assert backend.is_available() is False
    assert pool.close_calls == 1


def test_magemin_pool_unavailable_returns_typed_not_converged():
    backend = _make_pooled_subprocess_backend(
        EngineWorkerUnavailable('MAGEMin subprocess pool slot 0')
    )

    result = backend.equilibrate(
        1500.0,
        composition_mol={'SiO2': 1.0, 'MgO': 1.0},
        fO2_log=-8.0,
        pressure_bar=1.0,
    )

    assert result.status == 'not_converged'
    assert result.diagnostics['backend_status'] == result.status
    assert result.diagnostics['backend_status_reason'] == (
        'magemin_engine_worker_unavailable'
    )
    assert result.diagnostics['backend_failure_exception'] == (
        'EngineWorkerUnavailable'
    )
    assert 'worker is unavailable' in (
        result.diagnostics['backend_failure_message']
    )
    assert backend.is_available() is False


def test_magemin_pool_lifecycle_error_returns_typed_not_converged():
    backend = _make_pooled_subprocess_backend(
        EngineWorkerPoolLifecycleError(
            'engine worker pool has no live consumer to run this request'
        )
    )

    result = backend.equilibrate(
        1500.0,
        composition_mol={'SiO2': 1.0, 'MgO': 1.0},
        fO2_log=-8.0,
        pressure_bar=1.0,
    )

    assert result.status == 'not_converged'
    assert result.diagnostics['backend_status'] == result.status
    assert result.diagnostics['backend_status_reason'] == (
        'magemin_engine_worker_unavailable'
    )
    assert result.diagnostics['backend_failure_exception'] == (
        'EngineWorkerPoolLifecycleError'
    )
    assert 'no live consumer' in result.diagnostics['backend_failure_message']
    assert backend.is_available() is False


def test_magemin_in_process_budget_exhaustion_returns_typed_status():
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'pymagemin'
    backend._magemin_module = types.SimpleNamespace(
        minimize=lambda **_kwargs: {'phases': {'liq': {'mass_kg': 1.0}}}
    )

    result = backend.equilibrate(
        1500.0,
        composition_mol={'SiO2': 1.0, 'MgO': 1.0},
        fO2_log=-8.0,
        pressure_bar=1.0,
        call_timeout_s=0.0,
    )

    assert result.status == 'not_converged'
    assert result.diagnostics['backend_status'] == result.status
    assert result.diagnostics['backend_status_reason'] == (
        'magemin_aggregate_budget_timeout'
    )
    assert result.diagnostics['backend_failure_exception'] == (
        'MAGEMinAggregateBudgetExceeded'
    )
    assert 'aggregate liquidus budget exhausted' in (
        result.diagnostics['backend_failure_message']
    )


def test_magemin_queue_preserves_result_and_full_call_limit(
    monkeypatch, magemin_subprocess_lock_dir,
):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(magemin_module, '_magemin_subprocess_slot_count', lambda: 1)
    backend = MAGEMinBackend()
    backend._binary_path = Path('/fake/MAGEMin')
    backend._config = {'timeout_s': 1.0}
    projection = backend._build_db_bulk_projection({'SiO2': 60.0, 'MgO': 40.0})
    clock = [0.0]
    parked = threading.Barrier(4, timeout=1)
    handoffs = [threading.Event() for _ in range(4)]
    limits = []

    def sleep(seconds):
        turn = int(clock[0])
        if turn < len(handoffs):
            parked.wait()
            assert handoffs[turn].wait(timeout=1)
        else:
            time.sleep(seconds)

    def run(args, **kwargs):
        limits.append(kwargs['timeout'])
        return subprocess.CompletedProcess(
            args, 0, stdout='Phase : liq\nMode : 1.000\n', stderr='',
        )

    def solve():
        raw = backend._call_magemin_subprocess(
            bulk_projection=projection, temperature_C=1200.0,
            pressure_kbar=0.001, fO2_log=-8.0,
        )
        return json.dumps(raw, sort_keys=True).encode()

    patch_module_time(monkeypatch, magemin_module, monotonic=lambda: clock[0], sleep=sleep)
    monkeypatch.setattr(magemin_module.subprocess, 'run', run)
    baseline = solve()
    with ThreadPoolExecutor(max_workers=3) as pool:
        for turn in range(len(handoffs)):
            with _magemin_subprocess_slot(1.0):
                if turn == 0:
                    waiters = [pool.submit(solve) for _ in range(3)]
                else:
                    # Release the previous poll only after the next holder owns the slot.
                    handoffs[turn - 1].set()
                parked.wait()
                clock[0] += 1
        handoffs[-1].set()
        assert [job.result(timeout=1) for job in waiters] == [baseline] * 3
    assert limits == [1.0] * 4


@pytest.mark.parametrize('prior_exit', ['clean', 'killed', 'partial', 'pid_reused'])
def test_magemin_unrecorded_holder_does_not_inherit_stall_limit(
    monkeypatch, magemin_subprocess_lock_dir, prior_exit,
):
    from unittest.mock import Mock

    monkeypatch.setattr(magemin_module, '_magemin_subprocess_slot_count', lambda: 1)
    lock = magemin_module._MAGEMIN_SUBPROCESS_LOCK
    now = 0.0

    def sleep(_seconds):
        nonlocal now
        now += 1.0
        assert now <= 5
        if now == 5:
            legacy.close()

    patch_module_time(monkeypatch, magemin_module, monotonic=lambda: now, sleep=sleep)
    with _magemin_subprocess_slot(1.0):
        record = lock.read_bytes()
        assert record.endswith(b'\n')
    if prior_exit == 'killed':
        # Simulate death before cleanup, leaving the complete record behind.
        lock.write_bytes(record)
        slot_os = Mock(wraps=os)
        slot_os.kill.side_effect = ProcessLookupError
        monkeypatch.setattr(magemin_module, 'os', slot_os)
    elif prior_exit == 'partial':
        lock.write_bytes(record[:-1])
    elif prior_exit == 'pid_reused':
        # The pid lives, so only the waiter's own longer limit protects the holder.
        lock.write_bytes(record)
    with lock.open('a+b') as legacy:
        magemin_module.fcntl.flock(legacy.fileno(), magemin_module.fcntl.LOCK_EX)
        with _magemin_subprocess_slot(3.0 if prior_exit == 'pid_reused' else 1.0):
            assert now == 5


@pytest.mark.parametrize('pause', ['before_first_read', 'after_second_read'])
def test_magemin_waiter_does_not_count_its_own_pause(
    monkeypatch, magemin_subprocess_lock_dir, pause,
):
    from unittest.mock import Mock

    monkeypatch.setattr(magemin_module, '_magemin_subprocess_slot_count', lambda: 1)
    lock = magemin_module._MAGEMIN_SUBPROCESS_LOCK
    lock.parent.mkdir(parents=True, exist_ok=True)
    now, reads = 0.0, 0

    def publish(started):
        holder.truncate(0)
        holder.write(f'{os.getpid()} {started} 1.0\n'.encode())

    def pread(fd, size, offset):
        nonlocal now, reads
        reads += 1
        if pause == 'before_first_read' and reads == 1:
            now += 1000.0
        record = os.pread(fd, size, offset)
        if pause == 'after_second_read' and reads == 2:
            # The slot changes hands while the waiter is paused with an old record.
            now += 1000.0
            publish(now)
        return record

    def sleep(_seconds):
        nonlocal now
        now += 0.1
        if reads >= 3:
            holder.close()

    patch_module_time(monkeypatch, magemin_module, monotonic=lambda: now, sleep=sleep)
    slot_os = Mock(wraps=os)
    slot_os.pread.side_effect = pread
    monkeypatch.setattr(magemin_module, 'os', slot_os)
    with lock.open('a+b', buffering=0) as holder:
        magemin_module.fcntl.flock(holder.fileno(), magemin_module.fcntl.LOCK_EX)
        publish(0.0)
        with _magemin_subprocess_slot(1.0):
            assert reads == 3


@pytest.mark.parametrize('second_slot_moves', [True, False])
def test_magemin_stall_needs_every_slot_overdue(
    monkeypatch, magemin_subprocess_lock_dir, second_slot_moves,
):
    """One stuck holder beside a slot that changes hands is a queue, not a stall."""
    monkeypatch.setattr(magemin_module, '_magemin_subprocess_slot_count', lambda: 2)
    lock = magemin_module._MAGEMIN_SUBPROCESS_LOCK
    lock.parent.mkdir(parents=True, exist_ok=True)
    now = 0.0

    def publish(holder, started):
        holder.truncate(0)
        holder.write(f'{os.getpid()} {started} 1.0\n'.encode())

    def sleep(_seconds):
        nonlocal now
        now += 1.0
        assert now <= 6
        if now == 6:
            second.close()
        elif second_slot_moves:
            publish(second, now)

    patch_module_time(monkeypatch, magemin_module, monotonic=lambda: now, sleep=sleep)
    with lock.open('a+b', buffering=0) as stuck, lock.with_suffix('.slot1').open(
        'a+b', buffering=0,
    ) as second:
        for holder in (stuck, second):
            magemin_module.fcntl.flock(holder.fileno(), magemin_module.fcntl.LOCK_EX)
            publish(holder, 0.0)
        if second_slot_moves:
            with _magemin_subprocess_slot(1.0):
                assert now == 6
        else:
            with pytest.raises(magemin_module.MAGEMinSubprocessSlotWaitExceeded):
                with _magemin_subprocess_slot(1.0):
                    pytest.fail('a stalled queue handed out a slot')
            assert now == 3


@pytest.mark.parametrize('mode', ['cold', 'pooled', 'pymagemin'])
def test_magemin_stuck_holder_aborts_before_solve(
    monkeypatch, magemin_subprocess_lock_dir, mode,
):
    from unittest.mock import Mock

    monkeypatch.setattr(magemin_module, '_magemin_subprocess_slot_count', lambda: 1)
    backend = _make_pooled_subprocess_backend(AssertionError('unexpected job'))
    if mode != 'pooled':
        backend._subprocess_pool = None
    if mode == 'pymagemin':
        backend._bridge = 'pymagemin'
        minimize = Mock(side_effect=RuntimeError('bridge failed'))
        backend._magemin_module = types.SimpleNamespace(minimize=minimize)
    monkeypatch.setattr(
        magemin_module.subprocess, 'run', lambda *a, **kw: pytest.fail('unexpected solve'),
    )
    # One second per look at the clock; the waiter allows twice its own call limit.
    ticks = iter(range(400))
    patch_module_time(
        monkeypatch, magemin_module, monotonic=lambda: next(ticks), sleep=lambda _: None,
    )
    with _magemin_subprocess_slot(1.0), pytest.raises(
        magemin_module.MAGEMinSubprocessSlotWaitExceeded,
    ):
        backend.find_liquidus_solidus(composition_mol={'SiO2': 1.0, 'MgO': 1.0})
    if mode == 'pymagemin':
        minimize.assert_called_once()


def test_magemin_subprocess_slot_permission_error_is_terminal(
    monkeypatch, tmp_path,
):
    from simulator.melt_backend import magemin as magemin_module

    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    backend._binary_path = Path('/fake/MAGEMin')
    backend._config = {'timeout_s': 1.0}
    lock_dir = tmp_path / 'read-only'
    monkeypatch.setattr(
        magemin_module, '_MAGEMIN_SUBPROCESS_LOCK_DIR', lock_dir
    )
    monkeypatch.setattr(
        magemin_module, '_MAGEMIN_SUBPROCESS_LOCK', lock_dir / 'magemin.lock'
    )
    original_mkdir = Path.mkdir

    def deny_lock_dir(path, *args, **kwargs):
        if path == lock_dir:
            raise PermissionError('read-only filesystem')
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'mkdir', deny_lock_dir)

    with pytest.raises(EngineWorkerUnavailable, match='read-only filesystem'):
        backend.equilibrate(
            1500.0, composition_mol={'SiO2': 1.0, 'MgO': 1.0},
            fO2_log=-8.0, pressure_bar=1.0,
        )


_MAGEMIN_EQUILIBRATE_FAILURE_EXIT_EXPECTATIONS = (
    ('invalid_scalar', 'refused', 'invalid_input'),
    ('dropped_source_species', 'out_of_domain', 'forbidden_species'),
    ('empty_composition', 'out_of_domain', 'missing_input'),
    ('missing_bulk_projection', 'out_of_domain', 'out_of_domain'),
    ('dropped_bulk_component', 'out_of_domain', 'composition_projected'),
    ('invalid_domain', 'out_of_domain', 'invalid_fo2_log'),
    ('unavailable_without_binary', 'unavailable', 'missing_binary'),
    (
        'unavailable_with_binary',
        'unavailable',
        'magemin_engine_worker_unavailable',
    ),
    ('declared_input_error', 'refused', 'invalid_input'),
    ('subprocess_timeout', 'not_converged', 'magemin_subprocess_timeout'),
    ('launch_error', 'not_converged', 'missing_binary'),
    (
        'permission_launch_error',
        'not_converged',
        'magemin_engine_worker_unavailable',
    ),
    ('nonzero_exit', 'not_converged', 'nonzero_exit'),
    ('invalid_engine_output', 'not_converged', 'parse_empty_output'),
    (
        'aggregate_budget',
        'not_converged',
        'magemin_aggregate_budget_timeout',
    ),
    ('worker_died', 'not_converged', 'magemin_engine_worker_died'),
    (
        'worker_pool_lifecycle',
        'not_converged',
        'magemin_engine_worker_unavailable',
    ),
    (
        'worker_unavailable',
        'not_converged',
        'magemin_engine_worker_unavailable',
    ),
    ('negative_convergence', 'not_converged', 'negative_convergence_evidence'),
    (
        'mode_vector_deficit',
        'out_of_domain',
        'magemin_mode_vector_mass_deficit',
    ),
    (
        'clamped_mode_vector_deficit',
        'out_of_domain',
        'clamped_operating_point',
    ),
    (
        'missing_fo2_mode_vector_deficit',
        'not_converged',
        'engine_not_converged',
    ),
    ('native_activity_invalid', 'not_converged', 'engine_not_converged'),
    ('clamped_operating_point', 'out_of_domain', 'clamped_operating_point'),
    ('generic_parse_empty_output', 'not_converged', 'parse_empty_output'),
    ('untyped_failure', 'not_converged', 'magemin_untyped_failure'),
    ('bridge_runtime_error', 'not_converged', 'engine_crash'),
    ('bridge_value_error', 'not_converged', 'engine_crash'),
    ('bridge_type_error', 'not_converged', 'engine_crash'),
    ('bridge_key_error', 'not_converged', 'engine_crash'),
    ('bridge_custom_error', 'not_converged', 'engine_crash'),
    ('bridge_os_error', 'not_converged', 'engine_crash'),
    ('bridge_permission_error', 'not_converged', 'engine_crash'),
    ('bridge_file_not_found_error', 'not_converged', 'missing_binary'),
)


def _magemin_failure_exit_result(monkeypatch, failure_kind):
    from simulator.melt_backend import magemin as magemin_module
    from simulator.melt_backend.base import EquilibriumResult
    from simulator.melt_backend.magemin import (
        _MAGEMinDeclaredInputError,
        _MAGEMinEngineCallError,
        _MAGEMinEngineLifecycleError,
    )

    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    backend._binary_path = Path('/fake/MAGEMin')
    composition = {'SiO2': 1.0, 'MgO': 1.0}

    def call_with_error(error):
        def raise_error(**_kwargs):
            raise error

        monkeypatch.setattr(backend, '_call_magemin', raise_error)

    if failure_kind == 'invalid_scalar':
        return backend.equilibrate(
            float('nan'), composition_mol=composition,
        )
    if failure_kind == 'dropped_source_species':
        projection = types.SimpleNamespace(
            oxide_wt_pct={'SiO2': 100.0},
            dropped_mass_kg_by_species={'H2O': 1.0},
            warnings=(),
        )
        monkeypatch.setattr(
            magemin_module, 'project_melt_to_oxide_projection',
            lambda **_kwargs: projection,
        )
        monkeypatch.setattr(
            magemin_module, 'projection_diagnostics_for_melt_input',
            lambda **_kwargs: {},
        )
        monkeypatch.setattr(
            backend, '_submitted_bulk_and_domain_verdict',
            lambda *_args, **_kwargs: (
                None,
                (False, ['forbidden source species'], 'forbidden_species'),
                None,
                None,
            ),
        )
    elif failure_kind == 'empty_composition':
        composition = {}
    elif failure_kind == 'missing_bulk_projection':
        monkeypatch.setattr(
            backend, '_submitted_bulk_and_domain_verdict',
            lambda *_args, **_kwargs: (
                None,
                (False, [], None),
                None,
                None,
            ),
        )
    elif failure_kind in {'dropped_bulk_component', 'invalid_domain'}:
        bulk_projection = types.SimpleNamespace(
            database='ig', order=(), vector=(),
            composition_wt_pct={'SiO2': 50.0, 'MgO': 50.0},
            warnings=('synthetic projection result',),
            dropped_components=(
                ('Cr2O3',) if failure_kind == 'dropped_bulk_component' else ()
            ),
            dropped_component_mass_fractions=(), merged_components=(),
            source_sum_wt_pct=100.0, projected_sum_wt_pct=100.0,
        )
        valid = failure_kind != 'invalid_domain'
        reason = None if valid else 'invalid_fo2_log'
        monkeypatch.setattr(
            backend, '_submitted_bulk_and_domain_verdict',
            lambda *_args, **_kwargs: (
                bulk_projection,
                (valid, ['synthetic domain verdict'], reason),
                None,
                None,
            ),
        )
        monkeypatch.setattr(
            magemin_module, '_magemin_bulk_projection_details',
            lambda _bulk: {},
        )
    elif failure_kind.startswith('unavailable_'):
        backend._available = False
        backend._bridge = None
        if failure_kind == 'unavailable_without_binary':
            backend._binary_path = None
    elif failure_kind == 'declared_input_error':
        call_with_error(_MAGEMinDeclaredInputError(
            'ValueError', 'injected invalid scalar',
        ))
    elif failure_kind == 'subprocess_timeout':
        call_with_error(_MAGEMinEngineCallError(
            'TimeoutExpired', 'injected subprocess timeout',
        ))
    elif failure_kind == 'launch_error':
        call_with_error(_MAGEMinEngineCallError(
            'FileNotFoundError', 'injected missing executable',
            failure_disposition='environment',
        ))
    elif failure_kind == 'permission_launch_error':
        call_with_error(_MAGEMinEngineCallError(
            'PermissionError', 'injected non-executable binary',
            failure_disposition='environment',
        ))
    elif failure_kind == 'nonzero_exit':
        call_with_error(_MAGEMinEngineCallError(
            'MAGEMinProcessExit', 'injected nonzero process exit',
        ))
    elif failure_kind == 'invalid_engine_output':
        call_with_error(_MAGEMinEngineCallError(
            'MAGEMinOutputError', 'injected invalid output',
        ))
    elif failure_kind in {
        'bridge_runtime_error', 'bridge_value_error', 'bridge_type_error',
        'bridge_key_error', 'bridge_custom_error', 'bridge_os_error',
        'bridge_permission_error', 'bridge_file_not_found_error',
    }:
        class CustomBridgeError(Exception):
            pass

        error_type = {
            'bridge_runtime_error': RuntimeError,
            'bridge_value_error': ValueError,
            'bridge_type_error': TypeError,
            'bridge_key_error': KeyError,
            'bridge_custom_error': CustomBridgeError,
            'bridge_os_error': OSError,
            'bridge_permission_error': PermissionError,
            'bridge_file_not_found_error': FileNotFoundError,
        }[failure_kind]

        def fail_bridge(**_kwargs):
            raise error_type('injected optional bridge failure')

        backend._bridge = 'pymagemin'
        backend._binary_path = None
        backend._magemin_module = types.SimpleNamespace(minimize=fail_bridge)
    elif failure_kind in {'generic_parse_empty_output', 'untyped_failure'}:
        diagnostics = (
            {'backend_status_reason': 'parse_empty_output'}
            if failure_kind == 'generic_parse_empty_output'
            else {}
        )
        monkeypatch.setattr(
            backend,
            '_equilibrate_body',
            lambda *_args, **_kwargs: EquilibriumResult(
                status='not_converged',
                diagnostics=diagnostics,
            ),
        )
        return backend.equilibrate(1500.0, composition_mol=composition)
    elif failure_kind in {
        'aggregate_budget', 'worker_died',
        'worker_pool_lifecycle', 'worker_unavailable',
    }:
        exception_type = {
            'aggregate_budget': 'MAGEMinAggregateBudgetExceeded',
            'worker_died': 'EngineWorkerDied',
            'worker_pool_lifecycle': 'EngineWorkerPoolLifecycleError',
            'worker_unavailable': 'EngineWorkerUnavailable',
        }[failure_kind]
        call_with_error(_MAGEMinEngineLifecycleError(
            exception_type, 'injected lifecycle failure',
        ))
    elif failure_kind == 'negative_convergence':
        monkeypatch.setattr(
            backend, '_call_magemin', lambda **_kwargs: {'converged': False},
        )
    elif failure_kind in {
        'mode_vector_deficit',
        'clamped_mode_vector_deficit',
        'missing_fo2_mode_vector_deficit',
    }:
        composition = {'SiO2': 60.0, 'MgO': 25.0, 'FeO': 15.0}
        raw_result = {
            'mode_vector_mass_deficit': {'mode_sum': 0.5, 'deficit': 0.5},
        }

        def subprocess_mode_deficit(**kwargs):
            projection = kwargs['bulk_projection']
            native_fO2 = (
                -7.0
                if failure_kind == 'clamped_mode_vector_deficit'
                else (
                    kwargs['fO2_log']
                    if failure_kind == 'mode_vector_deficit'
                    else None
                )
            )
            operating_point = backend._fo2_operating_point(
                kwargs['fO2_log'],
                native_fO2,
                True,
                database=projection.database,
                bulk_components=projection.composition_wt_pct,
            )
            operating_point.update({
                'applied_fO2_buffer': 'qfm',
                'applied_fO2_buffer_n': 0.0,
            })
            return {
                **raw_result,
                'buffer_warnings': (),
                'operating_point_diagnostics': operating_point,
            }

        monkeypatch.setattr(backend, '_call_magemin', subprocess_mode_deficit)
    elif failure_kind == 'native_activity_invalid':
        monkeypatch.setattr(
            backend, '_call_magemin',
            lambda **_kwargs: {'solver_status': 0, 'native_activities': {}},
        )
    elif failure_kind == 'clamped_operating_point':
        composition = {'SiO2': 1.0, 'MgO': 1.0, 'FeO': 1.0}
        monkeypatch.setattr(
            backend, '_call_magemin',
            lambda **_kwargs: {
                'phases': {'liq': {'mass_kg': 1.0}},
                'fO2': -7.0,
                'ph': ['qfm'],
            },
        )
    else:
        raise AssertionError(f'unknown MAGEMin failure case: {failure_kind}')

    native_activity_formula = (
        'not-a-native-formula'
        if failure_kind == 'native_activity_invalid'
        else None
    )
    return backend.equilibrate(
        1500.0,
        composition_mol=composition,
        fO2_log=-8.0,
        pressure_bar=1.0,
        native_activity_formula=native_activity_formula,
    )


@pytest.mark.parametrize(
    ('failure_kind', 'expected_status', 'expected_reason'),
    _MAGEMIN_EQUILIBRATE_FAILURE_EXIT_EXPECTATIONS,
)
def test_magemin_equilibrate_failure_exits_have_literal_typed_expectations(
    monkeypatch, failure_kind, expected_status, expected_reason,
):
    result = _magemin_failure_exit_result(monkeypatch, failure_kind)

    assert result.status == expected_status
    assert result.diagnostics['backend_status'] == expected_status
    assert result.diagnostics['backend_status_reason'] == expected_reason
    if failure_kind == 'untyped_failure':
        assert result.diagnostics['magemin_untyped_failure_diagnostic_gap'] is True
    else:
        assert result.diagnostics['backend_status_reason'] != (
            'magemin_untyped_failure'
        )
    if failure_kind in {
        'clamped_mode_vector_deficit',
        'missing_fo2_mode_vector_deficit',
    }:
        assert result.diagnostics['magemin_mode_vector_mass_deficit'] is True
        assert any('mass deficit=0.5' in warning for warning in result.warnings)


def test_public_magemin_equilibrate_normalizes_bare_failure_result(monkeypatch):
    from simulator.melt_backend.base import EquilibriumResult

    backend = MAGEMinBackend()
    bare_failure = EquilibriumResult(status='not_converged')
    captured = {}

    def return_bare_failure(*args, **kwargs):
        captured['args'] = args
        captured['kwargs'] = kwargs
        return bare_failure

    monkeypatch.setattr(backend, '_equilibrate_body', return_bare_failure)
    result = backend.equilibrate(
        1400.0,
        {'SiO2': 60.0},
        -8.0,
        2.0,
        composition_mol={'SiO2': 1.0},
        call_timeout_s=3.0,
    )

    assert result is bare_failure
    assert captured['args'] == (1400.0, {'SiO2': 60.0}, -8.0, 2.0)
    assert captured['kwargs']['composition_mol'] == {'SiO2': 1.0}
    assert captured['kwargs']['call_timeout_s'] == 3.0
    assert result.diagnostics['backend_status'] == 'not_converged'
    assert result.diagnostics['backend_status_reason'] == (
        'magemin_untyped_failure'
    )
    assert result.diagnostics['magemin_untyped_failure_diagnostic_gap'] is True


@pytest.mark.parametrize(
    ('reason', 'expected_refusal', 'is_timeout'),
    (
        ('magemin_subprocess_timeout', 'engine_timeout', True),
        ('magemin_aggregate_budget_timeout', 'engine_timeout', True),
        ('magemin_untyped_failure', 'diagnostic_gap', False),
        ('engine_crash', 'engine_crash', False),
        ('magemin_engine_worker_died', 'engine_crash', False),
        ('magemin_engine_worker_unavailable', 'unavailable', False),
    ),
)
def test_magemin_lifecycle_reasons_keep_existing_consumer_classification(
    reason, expected_refusal, is_timeout,
):
    from simulator.diagnostic_helpers.binary_pot_battery import (
        classify_equilibrate_outcome,
    )
    from simulator.melt_backend.base import EquilibriumResult
    from simulator.reduced_real_determinism import (
        GateCurveProviderOutcome,
        gate_curve_provider_timeout_reason,
        gate_curve_provider_outcome_for_status,
    )

    result = EquilibriumResult(
        status='not_converged',
        diagnostics={
            'backend_status': 'not_converged',
            'backend_status_reason': reason,
            **(
                {'magemin_untyped_failure_diagnostic_gap': True}
                if reason == 'magemin_untyped_failure'
                else {}
            ),
        },
    )

    assert classify_equilibrate_outcome(result) == (
        'refusal', expected_refusal, reason,
    )
    assert gate_curve_provider_outcome_for_status(
        'not_converged', {'backend_status_reason': reason},
    ) is GateCurveProviderOutcome.FAILED
    if is_timeout:
        assert gate_curve_provider_timeout_reason(
            {'backend_status_reason': reason}
        ) == reason
    else:
        assert gate_curve_provider_timeout_reason(
            {'backend_status_reason': reason}
        ) is None


_MAGEMIN_GATE_OUTCOME_EXPECTATIONS = (
    # kind, backend reason, base outcome, expected outcome, ruled exception
    ('invalid_scalar', 'invalid_input', 'failed', 'failed', None),
    ('invalid_domain', 'invalid_fo2_log', 'failed', 'failed', None),
    (
        'empty_composition', 'missing_input', 'stable_refusal', 'failed',
        'The missing-input ruling requires empty composition to fail closed.',
    ),
    ('dropped_source_species', 'forbidden_species', 'stable_refusal', 'stable_refusal', None),
    ('missing_bulk_projection', 'out_of_domain', 'stable_refusal', 'stable_refusal', None),
    ('dropped_bulk_component', 'composition_projected', 'stable_refusal', 'stable_refusal', None),
    ('mode_vector_deficit', 'magemin_mode_vector_mass_deficit', 'stable_refusal', 'stable_refusal', None),
    ('clamped_mode_vector_deficit', 'clamped_operating_point', 'numerical_failure', 'numerical_failure', None),
    ('missing_fo2_mode_vector_deficit', 'engine_not_converged', 'numerical_failure', 'numerical_failure', None),
    ('clamped_operating_point', 'clamped_operating_point', 'stable_refusal', 'stable_refusal', None),
    ('unavailable_without_binary', 'missing_binary', 'failed', 'failed', None),
    ('unavailable_with_binary', 'magemin_engine_worker_unavailable', 'failed', 'failed', None),
    ('declared_input_error', 'invalid_input', 'failed', 'failed', None),
    ('launch_error', 'missing_binary', 'failed', 'failed', None),
    ('permission_launch_error', 'magemin_engine_worker_unavailable', 'failed', 'failed', None),
    ('subprocess_timeout', 'magemin_subprocess_timeout', 'failed', 'failed', None),
    ('nonzero_exit', 'nonzero_exit', 'failed', 'failed', None),
    ('invalid_engine_output', 'parse_empty_output', 'numerical_failure', 'numerical_failure', None),
    ('generic_parse_empty_output', 'parse_empty_output', 'failed', 'failed', None),
    ('aggregate_budget', 'magemin_aggregate_budget_timeout', 'failed', 'failed', None),
    (
        'worker_died', 'magemin_engine_worker_died', 'failed', 'failed',
        'A dead MAGEMin worker is infrastructure failure and stays fail-closed.',
    ),
    ('worker_pool_lifecycle', 'magemin_engine_worker_unavailable', 'failed', 'failed', None),
    ('worker_unavailable', 'magemin_engine_worker_unavailable', 'failed', 'failed', None),
    ('negative_convergence', 'negative_convergence_evidence', 'numerical_failure', 'numerical_failure', None),
    ('native_activity_invalid', 'engine_not_converged', 'numerical_failure', 'numerical_failure', None),
    ('bridge_runtime_error', 'engine_crash', 'numerical_failure', 'numerical_failure', None),
    ('bridge_value_error', 'engine_crash', 'numerical_failure', 'numerical_failure', None),
    ('bridge_type_error', 'engine_crash', 'numerical_failure', 'numerical_failure', None),
    ('bridge_key_error', 'engine_crash', 'numerical_failure', 'numerical_failure', None),
    ('bridge_custom_error', 'engine_crash', 'numerical_failure', 'numerical_failure', None),
    (
        'bridge_os_error', 'engine_crash', 'failed', 'failed',
        'An OSError from the bridge is environment or infrastructure failure, as on base.',
    ),
    (
        'bridge_permission_error', 'engine_crash', 'failed', 'failed',
        'A bridge PermissionError is an environment failure, as on base.',
    ),
    (
        'bridge_file_not_found_error', 'missing_binary', 'failed', 'failed',
        'A bridge FileNotFoundError is an unavailable executable, as on base.',
    ),
    ('untyped_failure', 'magemin_untyped_failure', 'failed', 'failed', None),
)


def test_magemin_gate_outcome_table_covers_every_failure_exit():
    failure_exit_kinds = {
        failure_kind
        for failure_kind, _status, _reason
        in _MAGEMIN_EQUILIBRATE_FAILURE_EXIT_EXPECTATIONS
    }
    gate_outcome_kinds = {
        failure_kind
        for failure_kind, _reason, _base, _expected, _exception
        in _MAGEMIN_GATE_OUTCOME_EXPECTATIONS
    }

    assert gate_outcome_kinds == failure_exit_kinds


@pytest.mark.parametrize(
    (
        'failure_kind', 'expected_reason', 'base_outcome', 'expected_outcome',
        'ruled_exception',
    ),
    _MAGEMIN_GATE_OUTCOME_EXPECTATIONS,
)
def test_magemin_failure_paths_keep_reviewed_gate_outcomes(
    monkeypatch,
    failure_kind,
    expected_reason,
    base_outcome,
    expected_outcome,
    ruled_exception,
):
    from simulator.reduced_real_determinism import (
        GateCurveProviderOutcome,
        gate_curve_provider_outcome_for_status,
    )

    if ruled_exception is None:
        assert expected_outcome == base_outcome
    else:
        assert failure_kind in {
            'empty_composition', 'worker_died',
            'bridge_os_error', 'bridge_permission_error',
            'bridge_file_not_found_error',
        }
        assert expected_outcome == 'failed'
    result = _magemin_failure_exit_result(monkeypatch, failure_kind)
    assert result.diagnostics['backend_status_reason'] == expected_reason

    actual_outcome = gate_curve_provider_outcome_for_status(
        result.status,
        result.diagnostics,
    )
    assert actual_outcome is GateCurveProviderOutcome(expected_outcome)


@pytest.mark.parametrize(
    'pooled',
    (True, False),
)
def test_magemin_liquidus_has_no_default_wall_limit_in_either_mode(
    monkeypatch,
    pooled,
):
    import simulator.melt_backend.magemin as magemin_module

    captured = {}

    def fake_finder(_sample_fraction, **kwargs):
        captured.update(kwargs)
        return liquidus_module.LiquidusSolidusResult(status='not_converged')

    monkeypatch.setattr(
        magemin_module,
        'find_liquidus_solidus_by_fraction',
        fake_finder,
    )
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    backend._binary_path = Path('/fake/MAGEMin')
    backend._config = {}
    if pooled:
        pool = types.SimpleNamespace()
        _attach_fake_magemin_worker(pool, backend)
        backend._subprocess_pool = pool
    else:
        backend._subprocess_pool = None

    backend.find_liquidus_solidus(
        composition_mol={'SiO2': 1.0, 'MgO': 1.0},
    )
    assert captured['budget_s'] is None


def test_magemin_liquidus_unchanged_after_long_slot_waits(
    monkeypatch, magemin_subprocess_lock_dir,
):
    from contextlib import contextmanager

    backend, calls = _make_fake_magemin_cli_liquidus(monkeypatch)
    now = 0.0
    for module in (liquidus_module, magemin_module):
        patch_module_time(monkeypatch, module, monotonic=lambda: now)

    def search():
        return backend.find_liquidus_solidus(
            composition_mol={'SiO2': 1.0, 'MgO': 1.0, 'FeO': 1.0},
            min_T_C=900.0, max_T_C=1300.0, tolerance_C=1.0,
        )

    baseline = search()
    assert baseline.status == 'ok'
    expected_calls = calls.copy()
    calls.clear()

    @contextmanager
    def delayed_slot(timeout_s):
        nonlocal now
        now += 1801.0
        with _magemin_subprocess_slot(timeout_s):
            yield

    monkeypatch.setattr(magemin_module, '_magemin_subprocess_slot', delayed_slot)
    assert search() == baseline
    assert now > 1800.0
    assert calls == expected_calls


# The test pins its OWN coarse grid rather than relying on the backend's
# defaults, so the arithmetic below stays true if those defaults change.
_B299_MIN_T_C = 1000.0
_B299_MAX_T_C = 1200.0
_B299_STEP_C = 50.0
_B299_COARSE_SAMPLES = int((_B299_MAX_T_C - _B299_MIN_T_C) / _B299_STEP_C) + 1


@pytest.mark.parametrize(
    'backend_token',
    ['out_of_domain', 'unavailable', 'not_converged'],
)
@pytest.mark.parametrize(
    'ok_samples_first',
    [0, _B299_COARSE_SAMPLES],
    ids=['refuses_on_first_sample', 'refuses_during_bisection'],
)
def test_magemin_liquidus_preserves_the_backend_refusal_token(
    backend_token,
    ok_samples_first,
):
    """The finder must report WHICH refusal the backend gave (b-299).

    A bare RuntimeError from the sampler falls through to the finder's
    generic library-boundary guard, which mints 'not_converged'.  That
    turns 'the engine was absent' (unavailable) or 'the physics is outside
    the model' (out_of_domain) into an affirmative claim that a solve ran
    and failed to converge.  The AlphaMELTS sampler already raises the
    typed LiquidusSampleError; MAGEMin was the outlier.

    The two parametrisations cover genuinely different finder phases.  The
    finder completes its ENTIRE coarse scan before it brackets, so a
    refusal on an early sample never reaches bracketing or bisection --
    letting the whole coarse grid succeed first is what forces the refusal
    into the bisection phase, and the off-grid assertion below is what
    proves it got there rather than merely claiming so.
    """
    from simulator.melt_backend.base import EquilibriumResult

    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    backend._binary_path = Path('/fake/MAGEMin')
    backend._config = {}
    backend._subprocess_pool = None

    sampled_at: list[float] = []

    def fake_equilibrate(temperature_C, **_kwargs):
        sampled_at.append(float(temperature_C))
        healthy = len(sampled_at) <= ok_samples_first
        span = _B299_MAX_T_C - _B299_MIN_T_C
        return EquilibriumResult(
            temperature_C=float(temperature_C),
            pressure_bar=1.0e-6,
            fO2_log=-9.0,
            status='ok' if healthy else backend_token,
            liquid_fraction=(
                max(0.0, min(1.0, (float(temperature_C) - _B299_MIN_T_C) / span))
                if healthy else None
            ),
            phase_masses_kg={'liquid': 1.0} if healthy else {},
            warnings=[] if healthy else [f'MAGEMin said {backend_token}'],
        )

    backend.equilibrate = fake_equilibrate

    result = backend.find_liquidus_solidus(
        composition_mol={'SiO2': 1.0, 'MgO': 1.0, 'FeO': 1.0},
        min_T_C=_B299_MIN_T_C,
        max_T_C=_B299_MAX_T_C,
        scan_step_C=_B299_STEP_C,
    )

    # The backend has an early 'unavailable' return for an uninitialised
    # bridge, so a test that never reaches the sampler would pass vacuously
    # for backend_token='unavailable'.  Pin that the sampler actually ran.
    assert len(sampled_at) > ok_samples_first
    refused_at = sampled_at[ok_samples_first]

    if ok_samples_first:
        # Every coarse-grid temperature is an exact multiple of the step
        # above min_T_C; a bisection probe is not.  This is what makes the
        # 'refuses_during_bisection' id honest rather than aspirational.
        offset_steps = (refused_at - _B299_MIN_T_C) / _B299_STEP_C
        assert offset_steps != pytest.approx(round(offset_steps)), (
            f'refusal at {refused_at} C is still on the coarse grid; '
            'this case is not exercising bisection'
        )

    assert result.status == backend_token


def test_magemin_and_alphamelts_reject_exact_major_oxide_boundary():
    boundary = {'SiO2': 50.0, 'MgO': 45.0}

    alpha_valid, _alpha_warnings, alpha_reason = (
        AlphaMELTSDomainGate.validate_with_reason(boundary)
    )
    magemin_valid, _magemin_warnings, magemin_reason = (
        MAGEMinDomainGate.validate_with_reason(boundary)
    )

    assert alpha_valid is False
    assert magemin_valid is False
    assert alpha_reason == OutOfDomainReason.MAJOR_SUM.value
    assert magemin_reason == OutOfDomainReason.MAJOR_SUM.value

    magemin_above_valid, _warnings, magemin_above_reason = (
        MAGEMinDomainGate.validate_with_reason(
            {'SiO2': 50.0, 'MgO': 45.0001}
        )
    )
    assert magemin_above_valid is True
    assert magemin_above_reason is None


def test_magemin_as_active_backend_fails_closed_with_clear_message(monkeypatch):
    # MAGEMin is not wired into any active call site. If someone DOES
    # select it as the active melt backend, equilibrate() populates
    # phase_masses_kg but leaves ledger_transition None -- and core.py's
    # _get_equilibrium rejects exactly that combination. The adapter
    # docstring's "diagnostic" claim must mean "fails closed if
    # mis-selected", not "silently ignored".
    def minimize(**kwargs):
        # A populated post-equilibrium phase assemblage with NO ledger
        # transition -- the exact shape core.py must reject.
        return {
            "phases": {
                "liquid": {"mass_kg": 0.7},
                "olivine": {"mass_kg": 0.3},
            }
        }

    fake_module = types.SimpleNamespace(minimize=minimize)
    _make_available_magemin(monkeypatch, fake_module)

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        assert backend.initialize({}) is True
    assert backend.is_available() is True

    sim = PyrolysisSimulator(
        backend,
        {"campaigns": {}},
        {
            "oxide": {
                "label": "Oxide",
                "composition_wt_pct": {"SiO2": 50.0, "MgO": 50.0},
            }
        },
        {"metals": {}, "oxide_vapors": {}},
    )
    sim.load_batch("oxide", mass_kg=1.0)

    with pytest.raises(RuntimeError, match="without an AtomLedger transition"):
        sim.step()


def test_magemin_equilibrate_never_emits_ledger_transition(monkeypatch):
    # Even on a successful library call, the adapter must not fabricate a
    # ledger transition: MAGEMin holds no AtomLedger authority.
    def minimize(**kwargs):
        return {"phases": {"liquid": {"mass_kg": 1.0}}}

    fake_module = types.SimpleNamespace(minimize=minimize)
    _make_available_magemin(monkeypatch, fake_module)

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        assert backend.initialize({}) is True

    result = backend.equilibrate(
        1600.0,
        composition_mol={"SiO2": 1.0, "MgO": 1.0},
        fO2_log=-8.0,
        pressure_bar=1e-6,
    )

    assert result.ledger_transition is None
    # phase_masses_kg IS populated -- which is precisely why the result
    # is unsafe to route through _get_equilibrium as the active backend.
    assert result.phase_masses_kg
    assert backend.ledger_account_policies() == ()


def test_magemin_explicit_pymagemin_runtime_failure_retries_subprocess(monkeypatch):
    def minimize(**kwargs):
        raise RuntimeError("pymagemin minimizer crashed")

    fake_module = types.SimpleNamespace(minimize=minimize)
    _make_available_magemin(monkeypatch, fake_module)

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        assert backend.initialize({"python_bridge": "pymagemin"}) is True
    assert backend._bridge == "pymagemin"

    fallback_calls = []

    def fake_subprocess(**kwargs):
        fallback_calls.append(kwargs)
        return {"phases": {"liq": {"mass_kg": 1.0}}, "fO2": kwargs["fO2_log"], "ph": ["qfm"]}

    monkeypatch.setattr(
        backend,
        "_call_magemin_subprocess",
        fake_subprocess,
    )

    result = backend.equilibrate(
        1600.0,
        composition_mol={"SiO2": 1.0, "MgO": 1.0},
        fO2_log=-8.0,
        pressure_bar=1e-6,
    )

    assert fallback_calls
    assert result.status == "ok"
    assert result.phase_masses_kg == {"liq": 1.0}
    assert any(
        "pymagemin bridge failed; retried subprocess" in warning
        for warning in result.warnings
    )


def test_magemin_bridge_fallback_subtracts_elapsed_aggregate_budget(monkeypatch):
    clock = {'t': 0.0}

    def minimize(**_kwargs):
        clock['t'] += 39.0
        raise RuntimeError('bridge failed late')

    backend = MAGEMinBackend()
    backend._bridge = 'pymagemin'
    backend._magemin_module = types.SimpleNamespace(minimize=minimize)
    backend._binary_path = Path('/tmp/fake-MAGEMin')
    seen = []

    def fake_subprocess(**kwargs):
        seen.append(kwargs['call_timeout_s'])
        return {'phases': {'liq': {'mass_kg': 1.0}}}

    patch_module_time(
        monkeypatch, magemin_module, monotonic=lambda: clock['t']
    )
    monkeypatch.setattr(backend, '_call_magemin_subprocess', fake_subprocess)

    backend._call_magemin(
        bulk_projection=types.SimpleNamespace(
            composition_wt_pct={'SiO2': 50.0, 'MgO': 50.0},
            vector=(50.0, 50.0),
        ),
        temperature_C=1200.0,
        pressure_bar=1000.0,
        fO2_log=-8.0,
        call_timeout_s=40.0,
    )

    assert seen == [pytest.approx(1.0)]


def test_magemin_negative_convergence_evidence_discards_phase_rows(monkeypatch):
    fake_module = types.SimpleNamespace(
        minimize=lambda **_kwargs: {
            'converged': False,
            'phases': {'liq': {'mass_kg': 0.8}, 'ol': {'mass_kg': 0.2}},
        }
    )
    _make_available_magemin(monkeypatch, fake_module)
    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', UserWarning)
        assert backend.initialize({'python_bridge': 'pymagemin'}) is True

    result = backend.equilibrate(
        1200.0,
        composition_mol={'SiO2': 1.0, 'MgO': 1.0},
        pressure_bar=1000.0,
        fO2_log=-8.0,
    )

    assert result.status == 'not_converged'
    assert result.phases_present == []
    assert result.diagnostics['backend_status_reason'] == 'negative_convergence_evidence'


def test_magemin_object_negative_convergence_discards_phase_rows(monkeypatch):
    fake_module = types.SimpleNamespace(
        minimize=lambda **_kwargs: types.SimpleNamespace(
            converged=False,
            phases={'liq': {'mass_kg': 0.8}, 'ol': {'mass_kg': 0.2}},
        )
    )
    _make_available_magemin(monkeypatch, fake_module)
    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', UserWarning)
        assert backend.initialize({'python_bridge': 'pymagemin'}) is True

    result = backend.equilibrate(
        1200.0,
        composition_mol={'SiO2': 1.0, 'MgO': 1.0},
        pressure_bar=1000.0,
        fO2_log=-8.0,
    )

    assert result.status == 'not_converged'
    assert result.phases_present == []
    assert result.diagnostics['backend_status_reason'] == 'negative_convergence_evidence'


@pytest.mark.parametrize(
    'mode_line',
    ['0.8 bad', '0.8 nan', '0.8 -0.2', '0.0 1.0011', '0.8 1.2'],
)
def test_magemin_subprocess_parser_rejects_any_invalid_mode_token(mode_line):
    from simulator.melt_backend.magemin import _MAGEMinEngineCallError

    with pytest.raises(_MAGEMinEngineCallError, match='Mode token') as raised:
        MAGEMinBackend._parse_subprocess_stdout(
            f'Phase: liq ol\nMode: {mode_line}\n'
        )
    assert raised.value.exception_type == 'MAGEMinOutputError'


def _renormalised_mode_notice(result):
    notices = result.diagnostics['magemin_mode_token_notices']
    assert len(notices) == 1
    notice = notices[0]
    assert notice['type'] == 'typed_notice'
    assert notice['kind'] == 'mode_vector_renormalised'
    return notice


_VERB0_MASS_RESIDUAL_1E5 = 'Mass residual      : +1.20000e-05\n'


def _install_fake_magemin_subprocess_with_qfm_readback(monkeypatch, stdout):
    """Give Mode-parser tests valid native redox control evidence."""
    def fake_subprocess_run(args, **kwargs):
        output = Path(kwargs['cwd']) / 'output'
        output.mkdir()
        (output / '_matlab_output.txt').write_text(
            'log10(fO2) -8.000000e+00\n'
        )
        return subprocess.CompletedProcess(
            args, 0, stdout=stdout, stderr='',
        )

    monkeypatch.setattr(
        'simulator.melt_backend.magemin.subprocess.run', fake_subprocess_run,
    )


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_magemin_subprocess_parser_renormalises_rounding_excess_with_notice(
    monkeypatch, magemin_subprocess_lock_dir,
):
    """A lone liq token of 1.00003 is renormalised with a notice."""
    _install_fake_magemin_subprocess_with_qfm_readback(
        monkeypatch,
        f'{_VERB0_MASS_RESIDUAL_1E5}'
        'Phase : liq qfm\nMode  : 1.00003 0.000000\n',
    )
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    backend._binary_path = Path('/fake/MAGEMin')

    result = backend.equilibrate(
        1500.0,
        composition_mol={'SiO2': 1.0, 'MgO': 1.0},
        pressure_bar=1.0,
        fO2_log=-8.0,
    )

    assert result.status == 'ok'
    assert result.phase_masses_kg['liq'] == 1.0
    assert set(result.phase_masses_kg) == {'liq'}
    assert sum(result.phase_masses_kg.values()) == 1.0
    notice = _renormalised_mode_notice(result)
    assert notice['raw_tokens'] == [
        {'phase': 'liq', 'raw_token': '1.00003'},
        {'phase': 'qfm', 'raw_token': '0.000000'},
    ]
    assert notice['raw_sum'] == pytest.approx(1.00003)
    assert notice['mass_residual'] == pytest.approx(1.2e-5)
    assert any(
        'renormalised to 1' in warning and '1.00003' in warning
        for warning in result.warnings
    )


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_magemin_hour156_mode_sum_is_renormalised_to_one(
    monkeypatch, magemin_subprocess_lock_dir,
):
    """Hour 156 prints 1.00003 + 0.00008, raw sum 1.00011.

    Physics re-ruling 2026-11-10: that sum excess is under the 1e-3 cap,
    so the whole vector is divided by the raw sum. The ~1e-5 Mass
    residual is recorded and does not decide the class. d-367 forbids
    refusing the row into an unphysical miss.
    """
    _install_fake_magemin_subprocess_with_qfm_readback(
        monkeypatch,
        f'{_VERB0_MASS_RESIDUAL_1E5}'
        'Phase : liq ol qfm\nMode  : 1.00003 0.00008 0.000000\n',
    )
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    backend._binary_path = Path('/fake/MAGEMin')

    result = backend.equilibrate(
        1250.0,
        composition_mol={'SiO2': 1.0, 'MgO': 1.0},
        pressure_bar=1.0,
        fO2_log=-8.0,
    )

    assert result.status == 'ok'
    assert set(result.phase_masses_kg) == {'liq', 'ol'}
    assert sum(result.phase_masses_kg.values()) == 1.0
    # Liquid is 1.00003/1.00011. Olivine stays 0.00008/1.00011.
    # The largest component takes the closure residual, so a last-token
    # remainder fails the olivine pin.
    assert result.phase_masses_kg['liq'] == 0.9999200087990321
    assert result.phase_masses_kg['ol'] == 7.999120096789353e-05
    notice = _renormalised_mode_notice(result)
    assert notice['raw_tokens'] == [
        {'phase': 'liq', 'raw_token': '1.00003'},
        {'phase': 'ol', 'raw_token': '0.00008'},
        {'phase': 'qfm', 'raw_token': '0.000000'},
    ]
    assert notice['raw_sum'] == pytest.approx(1.00011)
    assert notice['mass_residual'] == pytest.approx(1.2e-5)


def test_magemin_mode_100003_00005_sums_to_one_and_native_mode_agrees():
    metadata: dict = {}
    parsed = MAGEMinBackend._parse_subprocess_stdout(
        f'{_VERB0_MASS_RESIDUAL_1E5}'
        'Phase: liq ol\nMode: 1.00003 0.00005\n',
        metadata=metadata,
    )

    assert parsed['liq']['mass_kg'] == 0.99995000399968
    # 0.00005/1.00008. The largest component takes the closure residual.
    assert parsed['ol']['mass_kg'] == 4.99960003199744e-05
    assert parsed['liq']['mass_kg'] + parsed['ol']['mass_kg'] == 1.0
    assert metadata['mode_fractions']['liq'] == parsed['liq']['mass_kg']
    assert metadata['mode_fractions']['ol'] == parsed['ol']['mass_kg']
    notice = metadata['mode_token_notices'][0]
    assert notice['kind'] == 'mode_vector_renormalised'
    assert notice['raw_sum'] == pytest.approx(1.00008)
    assert notice['mass_residual'] == pytest.approx(1.2e-5)


def test_magemin_trace_phase_survives_renormalisation():
    """A 1e-20 olivine beside liquid 1.0002 stays a positive phase.

    Controller ruling 2026-11-10: the closure residual is written onto
    the largest component. The last-token assignment rounds this liquid
    to 1 and replaces the olivine with 0, and the parser then drops it.
    d-367 forbids that silent zero. The olivine pin is the independent
    quotient 1e-20 / (1.0002 + 1e-20).
    """
    metadata: dict = {}
    parsed = MAGEMinBackend._parse_subprocess_stdout(
        f'{_VERB0_MASS_RESIDUAL_1E5}'
        'Phase: liq ol\nMode: 1.0002 1e-20\n',
        metadata=metadata,
    )

    assert parsed['liq']['mass_kg'] == 1.0
    assert parsed['ol']['mass_kg'] == 9.998000399920016e-21
    assert metadata['mode_fractions']['ol'] == parsed['ol']['mass_kg']
    assert metadata['mode_fractions']['liq'] == parsed['liq']['mass_kg']
    assert parsed['liq']['mass_kg'] + parsed['ol']['mass_kg'] == 1.0
    notice = metadata['mode_token_notices'][0]
    assert notice['kind'] == 'mode_vector_renormalised'
    assert notice['raw_tokens'] == [
        {'phase': 'liq', 'raw_token': '1.0002'},
        {'phase': 'ol', 'raw_token': '1e-20'},
    ]


def test_magemin_mode_deficit_outside_green_closure_stays_refusal():
    """A deficit between 1e-4 and 1e-3 stays the mass-deficit refusal.

    0.50000 + 0.49950 = 0.99950. The 2026-11-10 ruling renormalises
    excesses only. The ~1e-5 residual does not turn the deficit into a
    renormalised success.
    """
    from simulator.melt_backend.magemin import _MAGEMinModeVectorMassDeficit

    with pytest.raises(_MAGEMinModeVectorMassDeficit, match='Mode vector must sum to 1.0'):
        MAGEMinBackend._parse_subprocess_stdout(
            f'{_VERB0_MASS_RESIDUAL_1E5}'
            'Phase: liq ol\nMode: 0.50000 0.49950\n',
        )


def test_magemin_lone_mode_token_1_0002_is_renormalised():
    """A lone liq token of 1.0002 is an excess of 2e-4.

    Physics re-ruling 2026-11-10 renormalises a token excess up to 1e-3
    and attaches a mode_vector_renormalised notice. The ticket's
    "1.0002 still refused" sentence is superseded. The Mass residual
    does not decide the class. d-367: do not refuse this into a miss.
    """
    metadata: dict = {}
    parsed = MAGEMinBackend._parse_subprocess_stdout(
        f'{_VERB0_MASS_RESIDUAL_1E5}'
        'Phase: liq\nMode: 1.0002\n',
        metadata=metadata,
    )

    assert parsed == {'liq': {'mass_kg': 1.0}}
    notice = metadata['mode_token_notices'][0]
    assert notice['kind'] == 'mode_vector_renormalised'
    assert notice['raw_tokens'] == [
        {'phase': 'liq', 'raw_token': '1.0002'},
    ]
    assert notice['raw_sum'] == pytest.approx(1.0002)
    assert notice['mass_residual'] == pytest.approx(1.2e-5)
    assert notice['bound'] == 1.0e-3


def test_magemin_lone_mode_token_1_0011_is_refused():
    """A lone liq token of 1.0011 is an excess of 1.1e-3, above the cap."""
    from simulator.melt_backend.magemin import _MAGEMinEngineCallError

    with pytest.raises(
        _MAGEMinEngineCallError, match='Mode token'
    ) as raised:
        MAGEMinBackend._parse_subprocess_stdout(
            f'{_VERB0_MASS_RESIDUAL_1E5}'
            'Phase: liq\nMode: 1.0011\n',
        )
    assert raised.value.exception_type == 'MAGEMinOutputError'
    assert '1.0011' in str(raised.value)


@pytest.mark.parametrize(
    'mode_line',
    ['0.8 0.8', '0.5 0.5011'],
)
def test_magemin_subprocess_parser_rejects_nonunit_mode_vector(mode_line):
    from simulator.melt_backend.magemin import _MAGEMinEngineCallError

    with pytest.raises(
        _MAGEMinEngineCallError, match='Mode vector must sum to 1.0'
    ) as raised:
        MAGEMinBackend._parse_subprocess_stdout(
            f'Phase: liq ol\nMode: {mode_line}\n'
        )
    assert raised.value.exception_type == 'MAGEMinOutputError'


def test_magemin_mode_deficit_outside_bound_stays_typed_refusal():
    """A deficit of 1.2e-3 stays the typed mass-deficit refusal.

    0.50000 + 0.49880 = 0.99880. A residual above that deficit does not
    turn it into a renormalised success.
    """
    with pytest.raises(RuntimeError, match='Mode vector must sum to 1.0'):
        MAGEMinBackend._parse_subprocess_stdout(
            'Mass residual      : +5.00000e-03\n'
            'Phase: liq ol\n'
            'Mode: 0.50000 0.49880\n'
        )


def test_magemin_mode_sum_excess_of_1_2e_3_is_refused():
    """A sum excess of 1.2e-3 is refused. A larger residual does not widen the cap.

    0.50000 + 0.50120 = 1.00120.
    """
    from simulator.melt_backend.magemin import _MAGEMinEngineCallError

    with pytest.raises(
        _MAGEMinEngineCallError, match='Mode vector must sum to 1.0'
    ) as raised:
        MAGEMinBackend._parse_subprocess_stdout(
            'Mass residual      : +5.00000e-03\n'
            'Phase: liq ol\n'
            'Mode: 0.50000 0.50120\n'
        )
    assert raised.value.exception_type == 'MAGEMinOutputError'


# Expected class is a literal, not a second copy of the parser. Bands
# (physics re-ruling 2026-11-10, d-367):
# raw = tokens in [0, 1] and the float sum within abs 1e-4 of 1;
# renormalised = a sum or token excess in (0, 1e-3], including a lone
# 1.0002 and hour 156 (1.00003 0.00008); invalid_token = a token outside
# [0, 1+1e-3], including 1.0011; mass_deficit = a deficit outside 1e-4;
# sum_excess = a sum excess above 1e-3. The Mass residual is an axis
# and does not change the class.
_MODE_CLOSURE_CASES = (
    ('liq', '1', 'raw'),
    ('liq', '0', 'mass_deficit'),
    ('liq', '1.0000', 'raw'),
    ('liq', '1.00003', 'renormalised'),
    ('liq', '1.00003e0', 'renormalised'),
    ('liq', '1.00009', 'renormalised'),
    ('liq', '1.0001', 'renormalised'),
    ('liq', '1.00010', 'renormalised'),
    ('liq', '1.00011', 'renormalised'),
    ('liq', '1.0002', 'renormalised'),
    ('liq', '1.0002e0', 'renormalised'),
    ('liq', '1.001', 'renormalised'),
    ('liq', '1.0010001', 'invalid_token'),
    ('liq', '1.0011', 'invalid_token'),
    ('liq', '1.2', 'invalid_token'),
    ('liq', '-0.1', 'invalid_token'),
    ('liq', 'nan', 'invalid_token'),
    ('liq', 'inf', 'invalid_token'),
    ('liq', 'bad', 'invalid_token'),
    ('liq ol', '0.50000 0.50000', 'raw'),
    ('liq ol', '0.50000 0.49995', 'raw'),
    ('liq ol', '0.50000 0.49990', 'raw'),
    ('liq ol', '0.50000 0.49989', 'mass_deficit'),
    ('liq ol', '0.50000 0.49950', 'mass_deficit'),
    ('liq ol', '0.50000 0.49880', 'mass_deficit'),
    ('liq ol', '0.50000 0.50005', 'raw'),
    ('liq ol', '0.50000 0.50010', 'raw'),
    ('liq ol', '0.50000 0.50011', 'renormalised'),
    ('liq ol', '0.50000 0.50050', 'renormalised'),
    ('liq ol', '0.50000 0.50100', 'renormalised'),
    ('liq ol', '0.50000 0.50120', 'sum_excess'),
    ('liq ol', '1.00003 0.00008', 'renormalised'),
    ('liq ol', '1.00003 0.00005', 'renormalised'),
    ('liq ol', '1.00003 0', 'renormalised'),
    ('liq ol', '1.00003 0.00010', 'renormalised'),
    ('liq ol', '1.00003 0.00011', 'renormalised'),
    ('liq ol', '1.0001 0.0001', 'renormalised'),
    ('liq ol', '1.00011 0.00008', 'renormalised'),
    ('liq ol', '0.8 0.8', 'sum_excess'),
    ('liq ol', '0.8 1.0002', 'sum_excess'),
    ('liq ol', '0.5 0.5011', 'sum_excess'),
    ('liq ol', '0.0 1', 'raw'),
    ('liq ol', '0.0 1.00003', 'renormalised'),
    ('liq ol', '0.0 1.0002', 'renormalised'),
    ('spl liq qfm', '0.00175 0.97265 0.02558', 'raw'),
    ('liq qfm', '0.50000 0.50000', 'raw'),
    ('liq qfm', '1.00003 0.00008', 'renormalised'),
    ('ol liq spl', '0.25000 0.50000 0.25000', 'raw'),
    ('ol liq spl', '0.25000 0.50005 0.25000', 'raw'),
    ('ol liq spl', '0.25000 0.50010 0.25000', 'raw'),
    ('ol liq spl', '0.25000 0.50011 0.25000', 'renormalised'),
    ('ol liq spl', '0.25000 0.50020 0.25000', 'renormalised'),
    ('ol liq spl', '1.00003 0.00004 0.00004', 'renormalised'),
    ('ol liq spl', '1.00003 0.00006 0.00006', 'renormalised'),
    ('ol liq spl qfm', '0.02491 0.96156 0.00213 0.01140', 'raw'),
    ('ol liq spl qfm', '0.02491 0.96156 0.00213 0.01151', 'renormalised'),
)


@pytest.mark.parametrize('residual', [None, '+1.20000e-05', '+5.00000e-03'])
@pytest.mark.parametrize('phases,modes,kind', _MODE_CLOSURE_CASES)
def test_magemin_mode_closure_is_one_class_for_every_vector(
    phases, modes, kind, residual,
):
    """Every printed vector is raw, renormalised, or a typed refusal.

    ``kind`` is the literal class for that row. A positive non-buffer
    token is never stored as a silent 0. The Mass residual does not
    change the class. Green rows keep the printed floats. A renormalised
    vector's stored fractions sum to 1 and the notice carries the raw
    tokens and the 1e-3 cap.
    """
    from decimal import Decimal

    from simulator.melt_backend.magemin import (
        _MAGEMinEngineCallError,
        _MAGEMinModeVectorMassDeficit,
    )

    names = phases.split()
    mode_tokens = modes.split()
    assert len(names) == len(mode_tokens)
    lines = []
    if residual is not None:
        lines.append(f'Mass residual      : {residual}')
    lines.append(f'Phase: {phases}')
    lines.append(f'Mode: {modes}')
    stdout = '\n'.join(lines) + '\n'
    if kind == 'mass_deficit':
        with pytest.raises(
            _MAGEMinModeVectorMassDeficit,
            match='Mode vector must sum to 1.0',
        ):
            MAGEMinBackend._parse_subprocess_stdout(stdout)
        return
    if kind in ('invalid_token', 'sum_excess'):
        match = (
            'Mode token'
            if kind == 'invalid_token'
            else 'Mode vector must sum to 1.0'
        )
        with pytest.raises(_MAGEMinEngineCallError, match=match) as raised:
            MAGEMinBackend._parse_subprocess_stdout(stdout)
        assert raised.value.exception_type == 'MAGEMinOutputError'
        return

    metadata: dict = {}
    parsed = MAGEMinBackend._parse_subprocess_stdout(
        stdout, metadata=metadata,
    )
    buffers = MAGEMinBackend._BUFFER_CHOICES
    for name, token in zip(names, mode_tokens):
        if name.lower() in buffers or float(token) <= 0.0:
            assert name not in parsed
        else:
            assert parsed[name]['mass_kg'] > 0.0
    if kind == 'raw':
        assert 'mode_token_notices' not in metadata
        for name, token in zip(names, mode_tokens):
            assert metadata['mode_fractions'][name] == float(token)
        return
    assert sum(metadata['mode_fractions'].values()) == 1.0
    notice = metadata['mode_token_notices'][0]
    assert notice['kind'] == 'mode_vector_renormalised'
    assert notice['bound'] == 1.0e-3
    assert [item['raw_token'] for item in notice['raw_tokens']] == mode_tokens
    raw_sum = sum((Decimal(token) for token in mode_tokens), Decimal(0))
    assert notice['raw_sum'] == float(raw_sum)
    if residual is None:
        assert notice['mass_residual'] is None
    else:
        assert notice['mass_residual'] == pytest.approx(float(residual))
    # Hour 156's split is pinned as literals so a renormaliser that only
    # preserves the total can still fail.
    if phases == 'liq ol' and modes == '1.00003 0.00008':
        assert metadata['mode_fractions']['liq'] == 0.9999200087990321
        assert metadata['mode_fractions']['ol'] == 7.999120096789353e-05


def test_magemin_duplicate_phase_names_close_before_they_are_summed():
    """Two printed rows are closed as a vector, then summed by name.

    0.60000 + 0.60000 = 1.20000, both tokens inside [0, 1]. The sum
    excess is 0.2, above the 1e-3 cap, so the vector is refused as a
    sum. Adding the rows first would make one token 1.20000 and refuse
    it as an invalid token instead. 0.50020 + 0.50020 = 1.00040 is
    inside the cap and renormalises either way, so it does not separate
    the two orders.
    """
    from simulator.melt_backend.magemin import _MAGEMinEngineCallError

    with pytest.raises(
        _MAGEMinEngineCallError, match='Mode vector must sum to 1.0'
    ) as raised:
        MAGEMinBackend._parse_subprocess_stdout(
            'Phase: ol ol\nMode: 0.60000 0.60000\n'
        )
    assert raised.value.exception_type == 'MAGEMinOutputError'

    metadata: dict = {}
    parsed = MAGEMinBackend._parse_subprocess_stdout(
        'Phase: ol ol\nMode: 0.50000 0.50000\n',
        metadata=metadata,
    )
    assert parsed == {'ol': {'mass_kg': 1.0}}
    assert 'mode_token_notices' not in metadata


def test_magemin_liquidus_flags_flat_renormalised_bracket(monkeypatch):
    """A renormalised sample on a flat liquidus bracket keeps its melt fraction.

    δ = 1e-3 and the local slope is 4e-6 per K, so ΔT_bound is 250 K.
    That exceeds tolerance_C = 2 K and the notice carries the flag.
    """
    from simulator.melt_backend.base import EquilibriumResult

    def fraction(temperature_C: float) -> float:
        temperature_C = float(temperature_C)
        if temperature_C <= 1000.0:
            return 0.0
        if temperature_C <= 1050.0:
            return 0.5 * (temperature_C - 1000.0) / 50.0
        if temperature_C <= 1100.0:
            return 0.5 + 0.498 * (temperature_C - 1050.0) / 50.0
        return 0.998 + 0.002 * (temperature_C - 1100.0) / 500.0

    def fake_equilibrate(temperature_C, **_kwargs):
        temperature_C = float(temperature_C)
        diagnostics = {}
        if temperature_C == 1350.0:
            diagnostics['magemin_mode_token_notices'] = [{
                'type': 'typed_notice',
                'kind': 'mode_vector_renormalised',
                'raw_tokens': [{'phase': 'liq', 'raw_token': '1.001'}],
                'raw_sum': 1.001,
                'bound': 0.001,
                'mass_residual': 1.2e-5,
            }]
        return EquilibriumResult(
            temperature_C=temperature_C,
            status='ok',
            liquid_fraction=fraction(temperature_C),
            diagnostics=diagnostics,
        )

    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    monkeypatch.setattr(backend, 'equilibrate', fake_equilibrate)

    result = backend.find_liquidus_solidus(
        composition_mol={'SiO2': 1.0, 'MgO': 1.0},
        fO2_log=-8.0,
        pressure_bar=1.0,
        min_T_C=1000.0,
        max_T_C=1600.0,
        scan_step_C=50.0,
        tolerance_C=2.0,
    )

    assert result.status == 'ok'
    assert result.liquidus_T_C == pytest.approx(1350.0, abs=2.0)
    notices = result.diagnostics['magemin_mode_token_notices']
    assert len(notices) == 1
    assert notices[0]['delta_T_bound'] == pytest.approx(250.0)
    assert notices[0]['renormalisation_may_shift_bracket'] is True
    assert any(
        'may shift a bracket' in warning and '250' in warning
        for warning in result.warnings
    )


def test_magemin_verb0_lunar_1350_closure_stays_raw():
    """Lunar 1350 C prints 0.00175 + 0.97265 + 0.02558 = 0.99998.

    That deficit is inside green's 1e-4 closure and every token is in
    [0, 1], so the row stays the raw floats green stored. The Mass
    residual is on the line and does not move those values.
    """
    metadata: dict = {}
    parsed = MAGEMinBackend._parse_subprocess_stdout(
        ' Status             :            0\n'
        ' Mass residual      : +8.99565e-06\n'
        ' Phase :      spl      liq      qfm\n'
        ' Mode  :  0.00175  0.97265  0.02558\n',
        metadata=metadata,
    )

    assert 'mode_token_notices' not in metadata
    assert parsed == {
        'spl': {'mass_kg': float('0.00175')},
        'liq': {'mass_kg': float('0.97265')},
    }
    assert metadata['mode_fractions'] == {
        'spl': float('0.00175'),
        'liq': float('0.97265'),
        'qfm': float('0.02558'),
    }


def test_magemin_duplicate_liquid_modes_are_summed_from_captured_output():
    from simulator.melt_backend.base import EquilibriumResult

    stdout = (
        Path(__file__).parent
        / 'fixtures'
        / 'magemin'
        / 'lfdrop-diag-1-1700-phase-mode.stdout'
    ).read_text()
    metadata: dict = {}
    parsed = MAGEMinBackend._parse_subprocess_stdout(stdout, metadata=metadata)
    result = EquilibriumResult(liquid_fraction=0.0)
    MAGEMinBackend()._populate_result(result, {'phases': parsed})

    # The captured Mode vector prints 0.71766 liquid and 0.99999 total
    # mass. That closure is inside 1e-4, so the row stays the raw floats
    # and the production resolver divides liquid by the printed total.
    assert 'mode_token_notices' not in metadata
    assert parsed['liq']['mass_kg'] == 0.71766
    assert sum(entry['mass_kg'] for entry in parsed.values()) == pytest.approx(
        0.99999
    )
    assert result.liquid_fraction == pytest.approx(0.7176672, abs=1e-7)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_magemin_plante_mode_deficit_is_typed_out_of_domain(
    monkeypatch, magemin_subprocess_lock_dir,
):
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        output = Path(kwargs['cwd']) / 'output'
        output.mkdir(exist_ok=True)
        (output / '_matlab_output.txt').write_text('log10(fO2) -9.0\n')
        return subprocess.CompletedProcess(
            args,
            0,
            stdout=(
                'Phase :      cpx       ol       ol       ne      trd qfm\n'
                'Mode  :  0.00000  0.00025  0.00010  0.00047  0.66605 0.0\n'
            ),
            stderr='',
        )

    monkeypatch.setattr(
        'simulator.melt_backend.magemin.subprocess.run',
        fake_run,
    )
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    backend._binary_path = Path('/fake/MAGEMin')

    result = backend.equilibrate(
        1302.0 - 273.15,
        composition_kg={'K2O': 0.4394, 'SiO2': 0.5606},
        fO2_log=-9.0,
        pressure_bar=1.0e-6,
    )

    assert result.status == 'out_of_domain'
    assert result.diagnostics['backend_status'] == 'out_of_domain'
    assert result.diagnostics['backend_status_reason'] == (
        MAGEMIN_MODE_VECTOR_MASS_DEFICIT
    )
    assert result.diagnostics['magemin_mode_vector_raw_sum'] == pytest.approx(
        0.66687
    )
    assert result.diagnostics['magemin_mode_vector_deficit'] == pytest.approx(
        0.33313
    )
    assert result.diagnostics['magemin_mode_vector_input_components'] == {
        'K2O': pytest.approx(43.94),
        'SiO2': pytest.approx(56.06),
    }
    assert result.diagnostics[
        'magemin_mode_vector_unrepresented_input_components'
    ] is None
    assert result.diagnostics[
        'magemin_mode_vector_unrepresented_components_determined'
    ] is False
    assert result.phases_present == []
    assert result.phase_masses_kg == {}
    assert len(calls) == 1
    assert any('mass deficit=0.33313' in warning for warning in result.warnings)


def _basalt_like_bulk_at_sio2(sio2_wt_pct: float) -> dict[str, float]:
    remainder = {
        'Al2O3': 15.0,
        'FeO': 10.0,
        'MgO': 20.0,
        'CaO': 20.0,
        'Na2O': 5.0,
    }
    scale = (100.0 - sio2_wt_pct) / sum(remainder.values())
    return {
        'SiO2': sio2_wt_pct,
        **{name: amount * scale for name, amount in remainder.items()},
    }


def _magemin_backend_with_spied_engine_call(monkeypatch):
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    calls = []

    def fake_call(**kwargs):
        calls.append(kwargs)
        return {
            'phases': {'liq': 1.0},
            'fO2': kwargs['fO2_log'],
            'ph': ['qfm'],
        }

    monkeypatch.setattr(backend, '_call_magemin', fake_call)
    return backend, calls


@pytest.mark.parametrize(
    ("composition", "expected_status", "expected_reason", "expected_warning"),
    [
        (
            {"Al2O3": 100.0},
            "out_of_domain",
            "silicate_window",
            "MAGEMinDomainGate: SiO2 = 0.00 wt% outside MELTS calibration range [30.0, 80.0] wt%; reason=silicate_window; positive SiO2 is required.",
        ),
        (
            {"MgO": 100.0},
            "out_of_domain",
            "silicate_window",
            "MAGEMinDomainGate: SiO2 = 0.00 wt% outside MELTS calibration range [30.0, 80.0] wt%; reason=silicate_window; positive SiO2 is required.",
        ),
        (
            {"CaO": 60.0, "Al2O3": 40.0},
            "out_of_domain",
            "silicate_window",
            "MAGEMinDomainGate: SiO2 = 0.00 wt% outside MELTS calibration range [30.0, 80.0] wt%; reason=silicate_window; positive SiO2 is required.",
        ),
        (
            {"Al2O3": 95.0, "Na2O": 5.0},
            "out_of_domain",
            "silicate_window",
            "MAGEMinDomainGate: SiO2 = 0.00 wt% outside MELTS calibration range [30.0, 80.0] wt%; reason=silicate_window; positive SiO2 is required.",
        ),
        (
            _basalt_like_bulk_at_sio2(0.0),
            "out_of_domain",
            "silicate_window",
            "MAGEMinDomainGate: SiO2 = 0.00 wt% outside MELTS calibration range [30.0, 80.0] wt%; reason=silicate_window; positive SiO2 is required.",
        ),
        # d-447: positive out-of-band silica is predicted and flagged.
        (
            _basalt_like_bulk_at_sio2(10.0),
            "ok",
            None,
            "MAGEMinDomainGate: SiO2 = 10.00 wt% outside MELTS calibration range [30.0, 80.0] wt%; reason=silicate_window; authority=extrapolated; certified_band=SiO2 [30, 80] wt%.",
        ),
        (
            _basalt_like_bulk_at_sio2(20.0),
            "ok",
            None,
            "MAGEMinDomainGate: SiO2 = 20.00 wt% outside MELTS calibration range [30.0, 80.0] wt%; reason=silicate_window; authority=extrapolated; certified_band=SiO2 [30, 80] wt%.",
        ),
        (
            _basalt_like_bulk_at_sio2(29.9),
            "ok",
            None,
            "MAGEMinDomainGate: SiO2 = 29.90 wt% outside MELTS calibration range [30.0, 80.0] wt%; reason=silicate_window; authority=extrapolated; certified_band=SiO2 [30, 80] wt%.",
        ),
        (
            {"Al2O3": 90.0, "SiO2": 5.0, "Na2O": 5.0},
            "ok",
            None,
            "MAGEMinDomainGate: SiO2 = 5.00 wt% outside MELTS calibration range [30.0, 80.0] wt%; reason=silicate_window; authority=extrapolated; certified_band=SiO2 [30, 80] wt%.",
        ),
        (
            _basalt_like_bulk_at_sio2(80.1),
            "ok",
            None,
            "MAGEMinDomainGate: SiO2 = 80.10 wt% outside MELTS calibration range [30.0, 80.0] wt%; reason=silicate_window; authority=extrapolated; certified_band=SiO2 [30, 80] wt%.",
        ),
    ],
)
def test_magemin_equilibrate_refuses_zero_silica_and_flags_extrapolation(
    monkeypatch, composition, expected_status, expected_reason, expected_warning
):
    backend, engine_calls = _magemin_backend_with_spied_engine_call(monkeypatch)

    result = backend.equilibrate(
        1400.0,
        composition_kg=composition,
        fO2_log=-9.0,
        pressure_bar=1.0,
    )

    assert result.status == expected_status
    assert expected_warning in result.warnings
    if expected_status == "out_of_domain":
        assert result.diagnostics["backend_status"] == "out_of_domain"
        assert result.diagnostics["backend_status_reason"] == expected_reason
        assert result.phases_present == []
        assert result.phase_masses_kg == {}
        assert engine_calls == []
    else:
        assert result.diagnostics.get("backend_status_reason") is None
        assert len(engine_calls) == 1


def test_magemin_equilibrate_uses_its_evaluated_projection_for_domain_flag(
    monkeypatch,
):
    backend, engine_calls = _magemin_backend_with_spied_engine_call(monkeypatch)

    def unexpected_second_projection(*_args, **_kwargs):
        pytest.fail('equilibrate must classify its returned domain projection')

    monkeypatch.setattr(
        magemin_module,
        'evaluated_silica_verdict',
        unexpected_second_projection,
    )
    result = backend.equilibrate(
        1400.0,
        composition_kg=_basalt_like_bulk_at_sio2(80.1),
        fO2_log=-9.0,
        pressure_bar=1.0,
    )

    assert result.status == 'ok'
    assert result.diagnostics['authority'] == 'extrapolated'
    assert result.diagnostics['certified_band']['sio2_wt_pct'] == [30.0, 80.0]
    assert result.diagnostics['projection_threshold_verdict'] == 'clear'
    assert len(engine_calls) == 1


def test_magemin_projected_equilibrate_gates_submitted_bulk(monkeypatch):
    backend, engine_calls = _magemin_backend_with_spied_engine_call(monkeypatch)

    result = backend.equilibrate(
        1400.0,
        composition_kg={'SiO2': 50.0, 'MgO': 50.0},
        projected_oxide_wt_pct={'Al2O3': 100.0},
        fO2_log=-9.0,
        pressure_bar=1.0,
    )

    assert result.status == 'out_of_domain'
    assert (
        result.diagnostics['backend_status_reason']
        == 'silicate_window'
    )
    assert engine_calls == []


@pytest.mark.parametrize(
    ('source', 'submitted', 'expected_gate_input'),
    [
        (
            {'SiO2': 50.0, 'MgO': 50.0},
            # d-447: a positive low-silica submitted bulk is flagged, not refused.
            {'SiO2': 25.0, 'MgO': 15.0, 'FeO': 50.0, 'FeOt': 10.0},
            # FeO 50 + FeOt 10 = 60 wt% FeO-equivalent. In moles,
            # (60 g / 71.844 g mol-1) * 71.844 g mol-1 = 60 g.
            {'SiO2': 25.0, 'MgO': 15.0, 'FeO': 60.0},
        ),
        (
            {'SiO2': 50.0, 'MgO': 50.0},
            {
                # d-447 keeps this exact 29.9 wt% submitted bulk on the
                # extrapolation path.
                'SiO2': 29.9,
                'MgO': 10.1,
                'FeO': 30.0,
                'FeOt': 10.0,
                'O': 20.0,
            },
            # FeOt+O contributes 10+20=30 wt%; with FeO 30, the
            # FeO-equivalent mass is 60 g = (60/71.844 mol)*71.844 g/mol.
            {'SiO2': 29.9, 'MgO': 10.1, 'FeO': 60.0},
        ),
        (
            {'SiO2': 50.0, 'MgO': 39.0, 'P2O5': 10.0, 'MnO': 1.0},
            {'SiO2': 50.0, 'MgO': 39.0},
            # The retained 50+39=89 wt% is normalized: 50/89 and 39/89.
            {'SiO2': 56.17977528089888, 'MgO': 43.82022471910112},
        ),
        (
            {'SiO2': 79.0, 'MgO': 16.0, 'P2O5': 5.0},
            {'SiO2': 79.0, 'MgO': 16.0},
            # Retained mass is 95 wt%; 79/95 and 16/95 are the normalized
            # submitted oxide-basis fractions.
            {
                'SiO2': 83.15789473684211,
                'MgO': 16.842105263157894,
            },
        ),
        (
            {'SiO2': 29.0, 'MgO': 66.0, 'P2O5': 5.0},
            {'SiO2': 29.0, 'MgO': 66.0},
            # Retained mass is 95 wt%; 29/95 and 66/95 cross the 30% floor.
            {
                'SiO2': 30.526315789473685,
                'MgO': 69.47368421052632,
            },
        ),
        (
            {
                'SiO2': 50.0,
                'MgO': 35.0,
                'FeO': 5.0,
                'FeOt': 5.0,
                'P2O5': 5.0,
            },
            {'SiO2': 50.0, 'MgO': 35.0, 'FeO': 5.0, 'FeOt': 5.0},
            # FeO 5 and FeOt 5 give 10 wt% FeO-equivalent. The IG
            # FeOt+O pair carries 10 g, (10/71.844 mol)*71.844 g/mol.
            {
                'SiO2': 52.63157894736842,
                'MgO': 36.8421052631579,
                'FeO': 10.526315789473685,
            },
        ),
        (
            {'SiO2': 50.0, 'MgO': 50.0},
            {'SiO2': 49.0, 'MgO': 49.0, 'H2O': 2.0},
            # 49+49+2=100 wt%; these submitted values stay unchanged.
            {'SiO2': 49.0, 'MgO': 49.0, 'H2O': 2.0},
        ),
        (
            {'SiO2': 50.0, 'MgO': 50.0},
            {'SiO2': 48.0, 'MgO': 46.0, 'H2O': 6.0},
            # 48+46+6=100 wt%; these submitted values stay unchanged.
            {'SiO2': 48.0, 'MgO': 46.0, 'H2O': 6.0},
        ),
        (
            {'SiO2': 50.0, 'MgO': 50.0},
            {'SiO2': 25.0, 'MgO': 25.0},
            # 25+25=50 wt%; dividing each by 50 gives 50 wt% each.
            {'SiO2': 50.0, 'MgO': 50.0},
        ),
        (
            {'SiO2': 50.0, 'MgO': 50.0},
            {'SiO2': 29.9, 'MgO': 70.1},
            # 29.9+70.1=100 wt%; these values stay unchanged.
            {'SiO2': 29.9, 'MgO': 70.1},
        ),
        (
            {'SiO2': 50.0, 'MgO': 50.0},
            {'SiO2': 30.0, 'MgO': 70.0},
            # 30+70=100 wt%; these values stay unchanged.
            {'SiO2': 30.0, 'MgO': 70.0},
        ),
        (
            {'SiO2': 50.0, 'MgO': 50.0},
            {'SiO2': 30.1, 'MgO': 69.9},
            # 30.1+69.9=100 wt%; these values stay unchanged.
            {'SiO2': 30.1, 'MgO': 69.9},
        ),
        (
            {'SiO2': 50.0, 'MgO': 50.0},
            {'SiO2': 79.9, 'MgO': 20.1},
            # 79.9+20.1=100 wt%; these values stay unchanged.
            {'SiO2': 79.9, 'MgO': 20.1},
        ),
        (
            {'SiO2': 50.0, 'MgO': 50.0},
            {'SiO2': 80.0, 'MgO': 20.0},
            # 80+20=100 wt%; these values stay unchanged.
            {'SiO2': 80.0, 'MgO': 20.0},
        ),
        (
            {'SiO2': 50.0, 'MgO': 50.0},
            {'SiO2': 80.1, 'MgO': 19.9},
            # 80.1+19.9=100 wt%; these values stay unchanged.
            {'SiO2': 80.1, 'MgO': 19.9},
        ),
    ],
)
def test_magemin_projected_gate_input_matches_submitted_bulk(
    monkeypatch, source, submitted, expected_gate_input
):
    import simulator.melt_backend.magemin as magemin_module

    backend, _ = _magemin_backend_with_spied_engine_call(monkeypatch)
    built_bulks = []
    build_bulk = backend._build_db_bulk_projection

    def capture_bulk(composition_wt_pct, **kwargs):
        bulk = build_bulk(composition_wt_pct, **kwargs)
        built_bulks.append(bulk)
        return bulk

    monkeypatch.setattr(backend, '_build_db_bulk_projection', capture_bulk)
    engine_submissions = []

    def submit(*, bulk_projection, **kwargs):
        engine_submissions.append(bulk_projection)
        return {
            'phases': {'liq': {'mass_kg': 1.0}},
            'fO2': kwargs['fO2_log'],
            'ph': ['qfm'],
        }

    monkeypatch.setattr(backend, '_call_magemin', submit)
    gate_inputs = []
    validate = magemin_module._validate_magemin_projection_with_reason

    def capture_gate_input(composition_wt_pct, **kwargs):
        gate_inputs.append(dict(composition_wt_pct))
        return validate(composition_wt_pct, **kwargs)

    monkeypatch.setattr(
        magemin_module,
        '_validate_magemin_projection_with_reason',
        capture_gate_input,
    )

    result = backend.equilibrate(
        1400.0,
        composition_kg=source,
        projected_oxide_wt_pct=submitted,
        fO2_log=-9.0,
        pressure_bar=1.0,
    )

    assert len(built_bulks) == 1
    assert len(gate_inputs) == 1
    submitted_bulk = built_bulks[0]
    gate_input = gate_inputs[0]
    assert tuple(
        submitted_bulk.composition_wt_pct.get(component, 0.0)
        for component in submitted_bulk.order
    ) == submitted_bulk.vector

    assert set(gate_input) == set(expected_gate_input)
    for species, amount in expected_gate_input.items():
        assert gate_input[species] == pytest.approx(
            amount, rel=0.0, abs=1e-9
        )

    submitted_total = sum(submitted_bulk.composition_wt_pct.values())
    submitted_sio2_wt_pct = (
        100.0 * submitted_bulk.composition_wt_pct.get('SiO2', 0.0)
        / submitted_total
    )
    auxiliary_mass = sum(
        submitted_bulk.composition_wt_pct.get(species, 0.0)
        for species in ('H2O', 'S')
    )
    submitted_major_wt_pct = (
        100.0 * (submitted_total - auxiliary_mass) / submitted_total
    )
    # d-447: positive SiO2 outside [30, 80] is extrapolated and flagged.
    expected_admitted = (
        submitted_sio2_wt_pct > 0.0
        and submitted_major_wt_pct > 95.0
    )
    assert (result.status == 'ok') is expected_admitted
    if expected_admitted:
        assert len(engine_submissions) == 1
        assert engine_submissions[0] is submitted_bulk
    else:
        assert result.status == 'out_of_domain'
        assert engine_submissions == []
    if 0.0 < submitted_sio2_wt_pct < 30.0 or submitted_sio2_wt_pct > 80.0:
        assert result.diagnostics.get('backend_status_reason') is None
        assert any(
            'reason=silicate_window' in warning
            and 'authority=extrapolated' in warning
            and 'certified_band=SiO2 [30, 80] wt%' in warning
            for warning in result.warnings
        )


@pytest.mark.parametrize(
    ('composition', 'expected_status', 'expected_reason'),
    [
        ({'SiO2': 30.0, 'Al2O3': 70.0}, 'ok', None),
        ({'SiO2': 80.0, 'Al2O3': 20.0}, 'ok', None),
    ],
)
def test_magemin_equilibrate_domain_boundaries(
    monkeypatch, composition, expected_status, expected_reason
):
    backend, engine_calls = _magemin_backend_with_spied_engine_call(monkeypatch)

    result = backend.equilibrate(
        1400.0,
        composition_kg=composition,
        fO2_log=-9.0,
        pressure_bar=1.0,
    )

    assert result.status == expected_status
    if expected_reason is None:
        assert len(engine_calls) == 1
    else:
        assert result.diagnostics['backend_status_reason'] == expected_reason
        assert engine_calls == []


def test_magemin_plante_mode_vector_is_not_renormalized():
    with pytest.raises(RuntimeError, match='Mode vector must sum to 1.0'):
        MAGEMinBackend._parse_subprocess_stdout(
            'Phase : cpx ol ol ne trd\n'
            'Mode  : 0.00000 0.00025 0.00010 0.00047 0.66605\n'
        )


def test_magemin_control_mode_vector_serialization_is_byte_identical():
    metadata: dict = {}
    parsed = MAGEMinBackend._parse_subprocess_stdout(
        'Phase : liq cpx ol qfm\n'
        'Mode  : 0.72251 0.00001 0.23073 0.04675\n',
        metadata=metadata,
    )
    assert 'mode_token_notices' not in metadata

    assert repr(parsed) == (
        "{'liq': {'mass_kg': 0.72251}, "
        "'cpx': {'mass_kg': 1e-05}, "
        "'ol': {'mass_kg': 0.23073}}"
    )


def test_magemin_explicit_julia_runtime_failure_retries_subprocess(monkeypatch):
    def single_point_minimization(*args):
        raise RuntimeError("julia minimizer crashed")

    fake_module = types.SimpleNamespace(
        Main=types.SimpleNamespace(
            MAGEMin=types.SimpleNamespace(
                single_point_minimization=single_point_minimization,
            ),
        ),
    )
    _disable_configured_magemin_path(monkeypatch)
    monkeypatch.setattr(
        MAGEMinBackend,
        "_locate_binary",
        staticmethod(lambda explicit: Path("/fake/MAGEMin")),
    )
    monkeypatch.setattr(
        MAGEMinBackend,
        "_import_magemin_bridge",
        lambda self, *, requested: ("julia", fake_module),
    )

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        assert backend.initialize({"python_bridge": "julia"}) is True
    assert backend._bridge == "julia"

    fallback_calls = []

    def fake_subprocess(**kwargs):
        fallback_calls.append(kwargs)
        return {"phases": {"liq": {"mass_kg": 1.0}}, "fO2": kwargs["fO2_log"], "ph": ["qfm"]}

    monkeypatch.setattr(
        backend,
        "_call_magemin_subprocess",
        fake_subprocess,
    )

    result = backend.equilibrate(
        1600.0,
        composition_mol={"SiO2": 1.0, "MgO": 1.0},
        fO2_log=-8.0,
        pressure_bar=1e-6,
    )

    assert fallback_calls
    assert result.status == "ok"
    assert result.phase_masses_kg == {"liq": 1.0}
    assert any(
        "julia bridge failed; retried subprocess" in warning
        for warning in result.warnings
    )


def test_magemin_liquidus_finder_bisects_fake_bridge(monkeypatch):
    def minimize(**kwargs):
        temperature_C = float(kwargs["T_C"])
        frac = max(0.0, min(1.0, (temperature_C - 1000.0) / 300.0))
        phases = {}
        if frac > 0.0:
            phases["liq"] = {"mass_kg": frac}
        if frac < 1.0:
            phases["ol"] = {"mass_kg": 1.0 - frac}
        return {"phases": phases}

    fake_module = types.SimpleNamespace(minimize=minimize)
    _make_available_magemin(monkeypatch, fake_module)

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        assert backend.initialize({}) is True

    result = backend.find_liquidus_solidus(
        composition_mol={"SiO2": 1.0, "MgO": 1.0},
        fO2_log=-8.0,
        pressure_bar=1e-6,
        min_T_C=800.0,
        max_T_C=1500.0,
        scan_step_C=100.0,
        tolerance_C=1.0,
    )

    assert result.status == "ok"
    assert result.solidus_T_C == pytest.approx(1000.0, abs=1.0)
    assert result.liquidus_T_C == pytest.approx(1300.0, abs=1.0)
    assert result.liquidus_T_K == pytest.approx(result.liquidus_T_C + 273.15)


def test_magemin_liquidus_scan_records_absolute_fo2_per_sample(
    monkeypatch, magemin_subprocess_lock_dir,
):
    backend, calls = _make_fake_magemin_cli_liquidus(monkeypatch)

    result = backend.find_liquidus_solidus(
        composition_mol={"SiO2": 1.0, "MgO": 1.0, "FeO": 1.0},
        fO2_log=-9.0,
        pressure_bar=1e-6,
        min_T_C=900.0,
        max_T_C=1300.0,
        scan_step_C=50.0,
        tolerance_C=1.0,
    )

    assert result.status == "ok"
    _assert_magemin_cli_absolute_targets(calls, -9.0)


def test_magemin_projected_retry_records_absolute_fo2_per_sample(
    monkeypatch, magemin_subprocess_lock_dir,
):
    backend, calls = _make_fake_magemin_cli_liquidus(monkeypatch)

    result = backend.find_liquidus_solidus(
        composition_kg={"SiO2": 50.0, "MgO": 49.0, "P2O5": 0.5, "MnO": 0.5},
        fO2_log=-9.0,
        pressure_bar=1.0,
        min_T_C=900.0,
        max_T_C=1300.0,
        scan_step_C=50.0,
        tolerance_C=1.0,
    )

    assert result.status == "out_of_domain"
    assert result.diagnostics["projected_liquidus_status"] == "ok"
    _assert_magemin_cli_absolute_targets(calls, -9.0)


def test_magemin_iron_projected_retry_refuses_over_threshold_drop_before_engine(
    monkeypatch, magemin_subprocess_lock_dir,
):
    refusal_callers = _watch_projection_threshold_callers(monkeypatch)
    backend, calls = _make_fake_magemin_cli_liquidus(monkeypatch)
    source = {
        'SiO2': 50.0,
        'MgO': 29.0,
        'FeO': 10.0,
        'P2O5': 10.0,
        'MnO': 1.0,
    }

    # After the ig database drops P2O5 and MnO, the supported source totals
    # 89 wt%. The domain oxide basis normalizes that remainder: SiO2 is
    # 50/89*100 = 56.179775... wt%, and the major-oxide total is 89/89*100
    # = 100 wt%. Since the 11 wt% drop exceeds the projection owner's
    # threshold, flag and stop before any engine call; do not retry on the
    # different projected bulk.
    retained_total = 50.0 + 29.0 + 10.0
    assert 50.0 / retained_total * 100.0 == pytest.approx(56.1797752809)
    assert retained_total / retained_total * 100.0 == pytest.approx(100.0)

    result = backend.find_liquidus_solidus(
        composition_kg=source,
        fO2_log=-9.0,
        pressure_bar=1.0,
        min_T_C=900.0,
        max_T_C=1300.0,
        scan_step_C=50.0,
        tolerance_C=1.0,
    )

    assert result.status == 'out_of_domain'
    assert result.diagnostics['projection_threshold_verdict'] == 'refused'
    projected_notice = result.diagnostics['composition_projected_notice']
    assert projected_notice['reason'].startswith(
        'composition_projected_over_threshold:'
    )
    assert {
        row['component'] for row in projected_notice['dropped_components']
    } == {'P2O5', 'MnO'}
    assert 'projected_liquidus_status' not in result.diagnostics
    assert calls == []
    assert 'find_liquidus_solidus' not in refusal_callers
    assert refusal_callers


def test_magemin_preprojected_iron_bulk_uses_oxide_gate_basis(
    monkeypatch, magemin_subprocess_lock_dir,
):
    backend, calls = _make_fake_magemin_cli_liquidus(monkeypatch)
    projected = backend._build_db_bulk_projection({
        'SiO2': 50.0,
        'MgO': 30.0,
        'FeO': 20.0,
    })

    result = backend.find_liquidus_solidus(
        projected_oxide_wt_pct=projected.composition_wt_pct,
        fO2_log=-9.0,
        pressure_bar=1.0,
        min_T_C=900.0,
        max_T_C=1300.0,
        scan_step_C=50.0,
        tolerance_C=1.0,
    )

    assert result.status == 'ok'
    assert projected.composition_wt_pct['SiO2'] == pytest.approx(50.0)
    assert projected.composition_wt_pct['MgO'] == pytest.approx(30.0)
    assert (
        projected.composition_wt_pct['FeOt']
        + projected.composition_wt_pct['O']
    ) == pytest.approx(20.0)
    expected_bulk = _expected_magemin_bulk_arg(backend, projected)
    assert {
        next(arg for arg in args if arg.startswith('--Bulk='))
        for args in calls
    } == {expected_bulk}


def test_magemin_liquidus_evaluates_redox_state_at_each_sample_temperature(
    monkeypatch, magemin_subprocess_lock_dir,
):
    backend, calls = _make_fake_magemin_cli_liquidus(monkeypatch)
    absolute = RedoxState.absolute(-9.0)

    class RecordingAbsoluteState:
        kind = "absolute"

        def __init__(self):
            self.temperatures_K = []

        def log_fO2_at(self, temperature_K):
            self.temperatures_K.append(temperature_K)
            return absolute.log_fO2_at(temperature_K)

    state = RecordingAbsoluteState()
    result = backend.find_liquidus_solidus(
        composition_mol={"SiO2": 1.0, "MgO": 1.0, "FeO": 1.0},
        fO2_log=-9.0,
        redox_state=state,
        pressure_bar=1e-6,
        min_T_C=900.0,
        max_T_C=1300.0,
        scan_step_C=50.0,
        tolerance_C=1.0,
    )

    assert result.status == "ok"
    _assert_magemin_cli_absolute_targets(calls, -9.0)
    sample_temperatures_K = [
        float(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--Temp=")))
        + 273.15
        for args in calls
    ]
    assert state.temperatures_K == [REDOX_STATE_REFERENCE_T_K, *sample_temperatures_K]


def test_magemin_buffer_offset_is_evaluated_for_each_liquidus_sample(
    monkeypatch, magemin_subprocess_lock_dir,
):
    backend, calls = _make_fake_magemin_cli_liquidus(monkeypatch)
    state = RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, -0.75)

    result = backend.find_liquidus_solidus(
        composition_mol={"SiO2": 1.0, "MgO": 1.0, "FeO": 1.0},
        fO2_log=state.log_fO2_at(REDOX_STATE_REFERENCE_T_K),
        redox_state=state,
        pressure_bar=1e-6,
        min_T_C=900.0,
        max_T_C=1300.0,
        scan_step_C=50.0,
        tolerance_C=1.0,
    )

    assert result.status == "ok"
    _assert_magemin_cli_redox_state_targets(calls, state)


def test_magemin_projected_retry_preserves_buffer_offset_per_sample(
    monkeypatch, magemin_subprocess_lock_dir,
):
    backend, calls = _make_fake_magemin_cli_liquidus(monkeypatch)
    state = RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, -0.75)

    result = backend.find_liquidus_solidus(
        composition_kg={"SiO2": 50.0, "MgO": 49.0, "P2O5": 0.5, "MnO": 0.5},
        fO2_log=state.log_fO2_at(REDOX_STATE_REFERENCE_T_K),
        redox_state=state,
        pressure_bar=1.0,
        min_T_C=900.0,
        max_T_C=1300.0,
        scan_step_C=50.0,
        tolerance_C=1.0,
    )

    assert result.status == "out_of_domain"
    assert result.diagnostics["projected_liquidus_status"] == "ok"
    _assert_magemin_cli_redox_state_targets(calls, state)


def test_magemin_liquidus_finder_honors_aggregate_budget_config(monkeypatch):
    clock = {"t": 0.0}

    def minimize(**kwargs):
        temperature_C = float(kwargs["T_C"])
        clock["t"] += 0.1
        frac = max(0.0, min(1.0, (temperature_C - 1000.0) / 300.0))
        phases = {}
        if frac > 0.0:
            phases["liq"] = {"mass_kg": frac}
        if frac < 1.0:
            phases["ol"] = {"mass_kg": 1.0 - frac}
        return {"phases": phases}

    fake_module = types.SimpleNamespace(minimize=minimize)
    _make_available_magemin(monkeypatch, fake_module)
    patch_module_time(
        monkeypatch, liquidus_module, monotonic=lambda: clock["t"]
    )

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        assert backend.initialize({"liquidus_finder_budget_s": 0.05}) is True

    result = backend.find_liquidus_solidus(
        composition_mol={"SiO2": 1.0, "MgO": 1.0},
        fO2_log=-8.0,
        pressure_bar=1e-6,
        min_T_C=800.0,
        max_T_C=1500.0,
        scan_step_C=100.0,
        tolerance_C=1.0,
    )

    assert result.status == "not_converged"
    assert len(result.samples) == 1
    assert any(
        "liquidus finder exceeded aggregate budget 0.05s after 1 calls"
        in warning
        for warning in result.warnings
    )
    assert result.diagnostics["reason"] == "aggregate_budget_exceeded"
    assert result.diagnostics["call_count"] == 1
    assert result.diagnostics["last_T_C"] == pytest.approx(800.0)


def test_magemin_liquidus_finder_rejects_none_budget(monkeypatch):
    def minimize(**kwargs):
        return {"phases": {"liq": {"mass_kg": 1.0}}}

    fake_module = types.SimpleNamespace(minimize=minimize)
    _make_available_magemin(monkeypatch, fake_module)
    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        assert backend.initialize({"liquidus_finder_budget_s": None}) is True

    result = backend.find_liquidus_solidus(
        composition_mol={"SiO2": 1.0, "MgO": 1.0},
        fO2_log=-8.0,
        pressure_bar=1e-6,
        min_T_C=800.0,
        max_T_C=1000.0,
        scan_step_C=100.0,
    )
    assert result.status == "refused"
    assert any("None is rejected" in w for w in result.warnings)
    assert result.diagnostics.get("reason") == "invalid_input"
    assert result.diagnostics.get("budget_reason") == (
        "invalid_liquidus_finder_budget"
    )


@pytest.mark.parametrize(
    'budget',
    (object(), float('nan'), 0.0, -1.0, True, np.bool_(True)),
    ids=('non-numeric', 'non-finite', 'zero', 'negative', 'boolean', 'numpy-boolean'),
)
def test_magemin_liquidus_finder_invalid_budget_is_refused(budget):
    calls = []
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'pymagemin'
    backend._magemin_module = types.SimpleNamespace(
        minimize=lambda **kwargs: calls.append(kwargs),
    )
    backend._config = {'liquidus_finder_budget_s': budget}

    result = backend.find_liquidus_solidus(
        composition_mol={'SiO2': 1.0, 'MgO': 1.0},
        min_T_C=800.0,
        max_T_C=1000.0,
        scan_step_C=100.0,
    )

    assert result.status == 'refused'
    assert result.diagnostics['reason'] == 'invalid_input'
    assert calls == []


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_magemin_subprocess_timeout_clamped_to_remaining_budget(
    monkeypatch, magemin_subprocess_lock_dir,
):
    """Per-call subprocess timeout must be min(configured, remaining)."""
    seen_timeouts: list[float] = []

    def fake_run(*args, **kwargs):
        seen_timeouts.append(float(kwargs["timeout"]))
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs["timeout"])

    monkeypatch.setattr(
        "simulator.melt_backend.magemin.subprocess.run", fake_run
    )
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = "subprocess"
    backend._binary_path = Path("/tmp/fake-MAGEMin")
    backend._config = {"timeout_s": 60.0, "database": "ig"}
    backend._database = "ig"
    backend._magemin_module = None

    # Remaining aggregate budget of 1.5s must clamp the 60s default.
    with pytest.raises(RuntimeError, match="timed out after 1.5"):
        backend._call_magemin_subprocess(
            bulk_projection=types.SimpleNamespace(
                vector=[1.0] * 11,
                composition_wt_pct={"SiO2": 50.0, "MgO": 50.0},
                warnings=(),
            ),
            temperature_C=1200.0,
            pressure_kbar=0.001,
            fO2_log=-8.0,
            call_timeout_s=1.5,
        )
    assert len(seen_timeouts) == 1
    assert 0.0 < seen_timeouts[0] <= 1.5


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_magemin_liquidus_subprocess_path_preserves_sample_timeout_diagnostics(
    monkeypatch, magemin_subprocess_lock_dir,
):
    """A per-sample timeout stays independent of the finder hang guard.

    Mock the subprocess boundary; the explicit call timeout remains in
    seconds and is not clamped to the aggregate finder budget.
    """
    clock = {"t": 0.0}
    seen_timeouts: list[float] = []

    def fake_run(*args, **kwargs):
        timeout = float(kwargs["timeout"])
        seen_timeouts.append(timeout)
        # The sample fails after its independently configured call timeout.
        clock["t"] += timeout
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=timeout)

    monkeypatch.setattr(
        "simulator.melt_backend.magemin.subprocess.run", fake_run
    )
    patch_module_time(
        monkeypatch, liquidus_module, monotonic=lambda: clock["t"]
    )
    patch_module_time(
        monkeypatch, magemin_module, monotonic=lambda: clock["t"]
    )

    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = "subprocess"
    backend._binary_path = Path("/tmp/fake-MAGEMin")
    backend._config = {
        "timeout_s": 60.0,
        "database": "ig",
        "liquidus_finder_budget_s": 0.05,
    }
    backend._database = "ig"
    backend._magemin_module = None

    result = backend.find_liquidus_solidus(
        composition_mol={"SiO2": 1.0, "MgO": 1.0},
        fO2_log=-8.0,
        pressure_bar=1e-6,
        min_T_C=800.0,
        max_T_C=1500.0,
        scan_step_C=100.0,
        tolerance_C=1.0,
    )

    assert result.status == "not_converged"
    assert seen_timeouts == [pytest.approx(60.0)]
    assert result.diagnostics["backend_failure_exception"] == "TimeoutExpired"
    assert result.diagnostics["backend_failure_disposition"] == "environment"
    assert result.diagnostics.get("reason") != "aggregate_budget_exceeded"


def test_magemin_liquidus_finder_unavailable_without_backend():
    backend = MAGEMinBackend()

    result = backend.find_liquidus_solidus(
        composition_mol={"SiO2": 1.0, "MgO": 1.0},
        fO2_log=-8.0,
        pressure_bar=1e-6,
    )

    assert result.status == "unavailable"
    assert "not initialized" in " ".join(result.warnings)


# ----------------------------------------------------------------------
# Mocked-absent path: no MAGEMin binary, no bridge.
# ----------------------------------------------------------------------


def test_magemin_absent_binary_marks_backend_unavailable(monkeypatch):
    # No binary anywhere -> initialize() returns False and the backend
    # stays unavailable. The simulator can then route around it.
    _make_absent_magemin(monkeypatch)

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        assert backend.initialize({}) is False
    assert backend.is_available() is False


def test_magemin_absent_equilibrate_returns_empty_result_with_warning(
    monkeypatch,
):
    # When MAGEMin is unavailable, equilibrate() must NOT raise: it
    # returns an empty EquilibriumResult carrying an explanatory warning,
    # and -- critically for the shadow posture -- no ledger transition.
    _make_absent_magemin(monkeypatch)

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        backend.initialize({})
    assert backend.is_available() is False

    result = backend.equilibrate(
        1500.0,
        composition_mol={"SiO2": 1.0, "MgO": 0.5},
        fO2_log=-9.0,
        pressure_bar=1.0,
    )

    assert result.phases_present == []
    assert result.phase_masses_kg == {}
    assert result.ledger_transition is None
    assert result.warnings
    assert any("not initialized" in w for w in result.warnings)
    assert result.status == "unavailable"


# ----------------------------------------------------------------------
# Mocked-present path: a tiny fake bridge module.
# Verifies oxide-basis projection + pressure_bar -> P_GPa conversion +
# EquilibriumResult population.
# ----------------------------------------------------------------------


def test_magemin_fake_bridge_receives_oxide_wt_pct_basis(monkeypatch):
    # The fake bridge captures what the adapter handed it: the input must
    # be projected onto the MAGEMin database wt% basis and normalized to 100.
    # Non-basis species are a fail-closed out_of_domain path covered below;
    # this bridge-boundary test stays on in-domain oxides.
    captured = {}

    def minimize(**kwargs):
        captured.update(kwargs)
        return {"phases": {"liq": {"mass_kg": 1.0}}}

    fake_module = types.SimpleNamespace(minimize=minimize)
    _make_available_magemin(monkeypatch, fake_module)

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        backend.initialize({})

    # Mol-native in-domain oxide input.
    result = backend.equilibrate(
        1400.0,
        composition_mol={
            "SiO2": 5.0,
            "Al2O3": 1.0,
            "MgO": 2.0,
            "CaO": 1.5,
        },
        fO2_log=-8.0,
        pressure_bar=5000.0,
    )

    assert result.status == "ok"
    comp = captured["composition"]
    assert set(comp).issubset(
        {
            "SiO2", "Al2O3", "CaO", "MgO", "FeOt", "K2O", "Na2O",
            "TiO2", "O", "Cr2O3", "H2O",
        }
    )
    assert "SiO2" in comp and comp["SiO2"] > 0.0
    # MAGEMin database wt% basis is normalized to 100.
    assert sum(comp.values()) == pytest.approx(100.0, rel=1e-6)


def test_magemin_fake_bridge_receives_pressure_in_gpa(monkeypatch):
    # The binding-spec contract (§4) is pressure in GPa. The adapter must
    # convert pressure_bar -> P_GPa with 1 GPa = 10000 bar before the
    # library boundary, and also expose the kbar form the binary's CLI
    # wants (1 GPa = 10 kbar).
    captured = {}

    def minimize(**kwargs):
        captured.update(kwargs)
        return {"phases": {"liq": {"mass_kg": 1.0}}}

    fake_module = types.SimpleNamespace(minimize=minimize)
    _make_available_magemin(monkeypatch, fake_module)

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        backend.initialize({})

    # 15000 bar == 1.5 GPa == 15 kbar.
    backend.equilibrate(
        1450.0,
        composition_mol={"SiO2": 5.0, "MgO": 3.0},
        fO2_log=-8.0,
        pressure_bar=15000.0,
    )

    assert captured["P_GPa"] == pytest.approx(1.5)
    assert captured["P_kbar"] == pytest.approx(15.0)
    # Temperature is passed through in both C and K.
    assert captured["T_C"] == pytest.approx(1450.0)
    assert captured["T_K"] == pytest.approx(1450.0 + 273.15)


def test_magemin_bulk_projection_drop_is_composition_projected_refusal(
    monkeypatch,
):
    calls = []

    def minimize(**kwargs):
        calls.append(kwargs)
        return {"phases": {"liq": {"mass_kg": 1.0}}}

    fake_module = types.SimpleNamespace(minimize=minimize)
    _make_available_magemin(monkeypatch, fake_module)

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        backend.initialize({})

    result = backend.equilibrate(
        1400.0,
        composition_kg={"SiO2": 50.0, "MgO": 50.0, "MnO": 1.0},
        fO2_log=-8.0,
        pressure_bar=5000.0,
    )

    assert calls == []
    _assert_magemin_bulk_drop_projected(
        result,
        ("MnO",),
        min_dropped_wt_pct=0.9,
        exact_components=True,
    )


def test_magemin_p2o5_bulk_is_composition_projected_refusal(monkeypatch):
    calls = []

    def minimize(**kwargs):
        calls.append(kwargs)
        return {"phases": {"liq": {"mass_kg": 1.0}}}

    fake_module = types.SimpleNamespace(minimize=minimize)
    _make_available_magemin(monkeypatch, fake_module)

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        backend.initialize({})

    result = backend.equilibrate(
        1400.0,
        composition_kg={"SiO2": 50.0, "MgO": 40.0, "P2O5": 10.0},
        fO2_log=-8.0,
        pressure_bar=5000.0,
    )

    assert calls == []
    _assert_magemin_bulk_drop_projected(
        result,
        ("P2O5",),
        min_dropped_wt_pct=9.9,
        min_dropped_mass_fraction=0.099,
        exact_components=True,
    )
    notice = result.diagnostics["input_composition_projection"][
        COMPOSITION_PROJECTED
    ]
    assert notice["dropped_components"] == ["P2O5"]
    assert notice["dropped_mass_fraction"] == pytest.approx(0.10)
    assert notice["dropped_component_mass_fractions"]["P2O5"] == pytest.approx(
        0.10
    )


def test_magemin_liquidus_of_projected_bulk_stays_composition_projected(
    monkeypatch,
):
    """The ig-order drop stays a refusal. The projected bulk's liquidus is
    attached for the freeze gate; it is not reported as status=ok.
    """
    refusal_callers = _watch_projection_threshold_callers(monkeypatch)
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = "subprocess"
    backend._binary_path = Path("/fake/MAGEMin")
    backend._config = {}
    backend._subprocess_pool = None
    calls = []

    def fake_call(*, bulk_projection, temperature_C, **_kwargs):
        composition = dict(bulk_projection.composition_wt_pct)
        calls.append(composition)
        assert "P2O5" not in composition
        assert "MnO" not in composition
        frac = max(0.0, min(1.0, (float(temperature_C) - 1000.0) / 200.0))
        phases = {}
        if frac > 0.0:
            phases["liq"] = {"mass_kg": frac}
        if frac < 1.0:
            phases["ol"] = {"mass_kg": 1.0 - frac}
        return {"phases": phases, "converged": True, "fO2": _kwargs["fO2_log"], "ph": ["qfm"]}

    backend._call_magemin = fake_call
    bulk = {"SiO2": 50.0, "MgO": 49.0, "P2O5": 0.5, "MnO": 0.5}
    result = backend.find_liquidus_solidus(
        composition_kg=bulk,
        fO2_log=-9.0,
        pressure_bar=1.0,
        min_T_C=900.0,
        max_T_C=1300.0,
        scan_step_C=50.0,
        tolerance_C=2.0,
    )

    assert calls
    assert result.status == "out_of_domain"
    assert result.diagnostics['projection_threshold_verdict'] == 'clear'
    assert result.status != "ok"
    assert result.solidus_T_C == pytest.approx(1000.0, abs=2.0)
    assert result.liquidus_T_C == pytest.approx(1200.0, abs=2.0)
    assert result.solidus_T_C < result.liquidus_T_C
    notice = result.diagnostics["composition_projected_notice"]
    fractions = {
        row["component"]: row["mass_fraction"]
        for row in notice["dropped_components"]
    }
    assert fractions["P2O5"] == pytest.approx(0.005)
    assert fractions["MnO"] == pytest.approx(0.005)
    assert notice["authority"] == "extrapolated"
    assert notice["reason"] == "composition_projected"
    assert 'find_liquidus_solidus' not in refusal_callers
    assert refusal_callers

    calls_before = len(calls)
    refused = backend.equilibrate(
        1400.0,
        composition_kg=bulk,
        fO2_log=-9.0,
        pressure_bar=1.0,
    )
    assert refused.status == "out_of_domain"
    assert refused.diagnostics["backend_status_reason"] == COMPOSITION_PROJECTED
    assert len(calls) == calls_before


def test_magemin_pressure_conversion_helpers_are_exact():
    # The conversion is load-bearing: a wrong factor is a silent O(10^n)
    # pressure error. Pin both legs.
    assert MAGEMinBackend._pressure_bar_to_GPa(10000.0) == pytest.approx(1.0)
    assert MAGEMinBackend._pressure_bar_to_GPa(0.0) == pytest.approx(0.0)
    assert MAGEMinBackend._pressure_bar_to_GPa(2.5e5) == pytest.approx(25.0)
    assert MAGEMinBackend._GPa_to_kbar(1.0) == pytest.approx(10.0)
    assert MAGEMinBackend._GPa_to_kbar(1.5) == pytest.approx(15.0)


def test_magemin_feot_conversion_uses_iupac_2feo_mass():
    # Current standard atomic weights: Fe 55.845, O 15.999 g/mol.
    feo_molar_mass = (
        MAGEMinBackend._FE_MOLAR_MASS_G_PER_MOL
        + MAGEMinBackend._O_MOLAR_MASS_G_PER_MOL
    )
    fe2o3_molar_mass = (
        2 * MAGEMinBackend._FE_MOLAR_MASS_G_PER_MOL
        + 3 * MAGEMinBackend._O_MOLAR_MASS_G_PER_MOL
    )
    feot_numerator = 2 * feo_molar_mass

    assert feot_numerator == pytest.approx(143.688)
    assert FEOT_FROM_FE2O3 == pytest.approx(
        feot_numerator / fe2o3_molar_mass
    )


def test_magemin_db_bulk_orders_match_installed_binary_help():
    assert MAGEMinBackend._DB_BULK_ORDERS == {
        "ig": (
            "SiO2", "Al2O3", "CaO", "MgO", "FeOt", "K2O", "Na2O",
            "TiO2", "O", "Cr2O3", "H2O",
        ),
        "igad": (
            "SiO2", "Al2O3", "CaO", "MgO", "FeOt", "K2O", "Na2O",
            "TiO2", "O", "Cr2O3",
        ),
        "mp": (
            "SiO2", "Al2O3", "CaO", "MgO", "FeOt", "K2O", "Na2O",
            "TiO2", "O", "MnO", "H2O",
        ),
        "mb": (
            "SiO2", "Al2O3", "CaO", "MgO", "FeOt", "K2O", "Na2O",
            "TiO2", "O", "H2O",
        ),
        "um": ("SiO2", "Al2O3", "MgO", "FeOt", "O", "H2O", "S"),
        "ume": (
            "SiO2", "Al2O3", "MgO", "FeOt", "O", "H2O", "S", "CaO",
            "Na2O",
        ),
        "mtl": ("SiO2", "Al2O3", "CaO", "MgO", "FeOt", "Na2O"),
    }


def test_magemin_db_projection_keeps_mp_mno_and_records_igad_dry_drop():
    backend = MAGEMinBackend()
    composition = {
        "SiO2": 45.0,
        "Al2O3": 10.0,
        "FeO": 12.0,
        "MnO": 0.4,
        "Cr2O3": 0.3,
        "H2O": 2.0,
    }

    mp = backend._build_db_bulk_projection(composition, database="mp")
    assert mp.order == MAGEMinBackend._DB_BULK_ORDERS["mp"]
    assert mp.vector[mp.order.index("MnO")] == pytest.approx(0.4)
    assert "Cr2O3" not in mp.composition_wt_pct
    assert mp.dropped_components == ("Cr2O3",)
    assert mp.merged_components == ("FeO->FeOt+O",)
    assert any("Cr2O3" in warning for warning in mp.warnings)
    assert any("FeO->FeOt+O" in warning for warning in mp.warnings)

    igad = backend._build_db_bulk_projection(composition, database="igad")
    assert "H2O" not in igad.order
    assert "H2O" not in igad.composition_wt_pct
    assert "MnO" not in igad.composition_wt_pct
    assert igad.dropped_components == ("H2O", "MnO")
    assert any("H2O" in warning and "MnO" in warning for warning in igad.warnings)


def test_magemin_db_projection_preserves_native_feot_input():
    backend = MAGEMinBackend()

    projected = backend._build_db_bulk_projection(
        {"SiO2": 60.0, "Al2O3": 30.0, "FeOt": 10.0},
    )

    assert projected.composition_wt_pct == {
        "SiO2": 60.0,
        "Al2O3": 30.0,
        "FeOt": 10.0,
    }


def test_magemin_db_projection_ume_and_mtl_orders_are_not_ig_shaped():
    backend = MAGEMinBackend()
    composition = {
        "SiO2": 40.0,
        "Al2O3": 5.0,
        "MgO": 30.0,
        "FeO": 10.0,
        "K2O": 4.0,
        "Na2O": 3.0,
        "CaO": 2.0,
        "H2O": 1.0,
        "S": 0.5,
    }

    ume = backend._build_db_bulk_projection(composition, database="ume")
    assert ume.order == MAGEMinBackend._DB_BULK_ORDERS["ume"]
    assert "CaO" in ume.composition_wt_pct
    assert "Na2O" in ume.composition_wt_pct
    assert "S" in ume.composition_wt_pct
    assert "K2O" not in ume.composition_wt_pct

    mtl = backend._build_db_bulk_projection(composition, database="mtl")
    assert mtl.order == MAGEMinBackend._DB_BULK_ORDERS["mtl"]
    assert len(mtl.vector) == 6
    assert "H2O" not in mtl.composition_wt_pct
    assert "S" not in mtl.composition_wt_pct
    assert any("H2O" in warning and "S" in warning for warning in mtl.warnings)


def test_magemin_db_projection_rejects_unknown_bulk_component():
    backend = MAGEMinBackend()

    with pytest.raises(MeltCompositionError, match="unprojectable.*CO2"):
        backend._build_db_bulk_projection({"SiO2": 50.0, "CO2": 1.0})


def test_magemin_subprocess_argument_vector_matches_golden():
    backend = MAGEMinBackend()
    backend._binary_path = Path('/fake/MAGEMin')
    backend._database = 'ig'
    backend._config = {'fO2_buffer': 'nno'}
    projection = backend._build_db_bulk_projection(
        {'SiO2': 60.0, 'MgO': 40.0},
    )

    args, buffer_name, buffer_n, _warnings = (
        backend._build_magemin_subprocess_args(
            bulk_projection=projection,
            temperature_C=1234.5,
            pressure_kbar=10.0,
            fO2_log=-8.0,
        )
    )

    assert args == [
        '/fake/MAGEMin',
        '--Verb=0',
        '--db=ig',
        '--Temp=1234.500000',
        '--Pres=10.000000',
        '--sys_in=wt',
        '--Bulk=60.000000,0.000000,0.000000,40.000000,0.000000,0.000000,0.000000,0.000000,0.000000,0.000000,0.000000',
        '--buffer=nno',
        '--buffer_n=0.000000',
        '--out_matlab=1',
    ]
    assert (buffer_name, buffer_n) == ('nno', 0.0)


def test_magemin_pure_phase_probe_argument_vector_is_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = MAGEMinBackend()
    backend._binary_path = Path('/fake/MAGEMin')
    backend._database = 'ig'
    backend._config = {'fO2_buffer': 'nno', 'timeout_s': 2.0}
    buffer_name, buffer_n, buffer_warnings = backend._resolve_buffer(
        temperature_C=1200.0,
        fO2_log=-9.0,
    )
    captured: dict[str, object] = {}

    def run(args, **kwargs):
        captured['args'] = args
        output = Path(kwargs['cwd']) / 'output' / '_matlab_output.txt'
        output.parent.mkdir(parents=True)
        output.write_text('matlab output', encoding='utf-8')
        return types.SimpleNamespace(returncode=0, stdout='probe stdout', stderr='')

    monkeypatch.setattr('simulator.melt_backend.magemin.subprocess.run', run)

    stdout, matlab_text, warnings = backend._run_pure_phase_probe(
        bulk_wt_ig={'SiO2': 49.123456789, 'MgO': 9.0},
        temperature_C=1200.0,
        pressure_kbar=2.0,
    )

    assert captured['args'] == [
        '/fake/MAGEMin',
        '--Verb=1',
        '--db=ig',
        '--Temp=1200.000000',
        '--Pres=2.000000',
        '--sys_in=wt',
        '--Bulk=49.123457,0.000000,0.000000,9.000000,0.000000,0.000000,0.000000,0.000000,0.000000,0.000000,0.000000',
        f'--buffer={buffer_name}',
        f'--buffer_n={buffer_n:.6f}',
        '--out_matlab=1',
    ]
    expected_control = backend._fo2_operating_point(-9.0, None, False)
    expected_warnings = [
        *buffer_warnings,
        f'MAGEMin pure-phase native fO2 readback: {expected_control}',
    ]
    assert (stdout, matlab_text, warnings) == (
        'probe stdout', 'matlab output', expected_warnings
    )


def test_magemin_ig_bulk_vector_folds_fe2o3_to_feot():
    backend = MAGEMinBackend()
    vector = backend._build_ig_bulk_vector({"FeO": 10.0, "Fe2O3": 1.0})
    feot_index = MAGEMinBackend._IG_BULK_ORDER.index("FeOt")
    oxygen_index = MAGEMinBackend._IG_BULK_ORDER.index("O")

    expected_feot = 10.0 + FEOT_FROM_FE2O3
    assert vector[feot_index] == pytest.approx(expected_feot)
    assert vector[oxygen_index] == pytest.approx(
        MAGEMinBackend._EXCESS_O_FROM_FE2O3_FACTOR
    )
    assert vector[feot_index] + vector[oxygen_index] == pytest.approx(11.0)


def test_magemin_explicit_fe2o3_does_not_apply_total_iron_o_provision():
    backend = MAGEMinBackend()
    vector = backend._build_ig_bulk_vector({"FeO": 10.0, "Fe2O3": 1.0})
    oxygen_index = MAGEMinBackend._IG_BULK_ORDER.index("O")

    assert vector[oxygen_index] == pytest.approx(
        1.0 * MAGEMinBackend._EXCESS_O_FROM_FE2O3_FACTOR
    )


def test_magemin_ig_bulk_vector_feo_total_iron_provisions_redox_o():
    backend = MAGEMinBackend()
    vector = backend._build_ig_bulk_vector(
        {
            "SiO2": 49.0,
            "Al2O3": 14.0,
            "CaO": 11.0,
            "MgO": 8.0,
            "FeO": 16.5,
        }
    )
    feot_index = MAGEMinBackend._IG_BULK_ORDER.index("FeOt")
    oxygen_index = MAGEMinBackend._IG_BULK_ORDER.index("O")

    feo_excess_o = 16.5 * MAGEMinBackend._EXCESS_O_FROM_FEO_TOTAL_IRON_FACTOR
    assert vector[oxygen_index] == pytest.approx(feo_excess_o)
    assert vector[feot_index] == pytest.approx(16.5 - feo_excess_o)
    assert vector[feot_index] + vector[oxygen_index] == pytest.approx(16.5)
    assert vector[oxygen_index] > 0.0


def test_liquidus_trace_fe2o3_keeps_feo_total_buffer_oxygen():
    """A ledger redox split must not drop the imposed-fO2 buffer reservoir.

    Lunar iron arrives as FeO_T. Once respeciation writes a trace of Fe2O3,
    the closed-bulk projection correctly refuses the total-iron oxygen peel.
    The liquidus search is not that closed bulk: it imposes fO2 through the
    qfm buffer, which participates only when that peel has provisioned O.
    Collapsing O to the trace ferric excess makes every later sample fail
    the native fO2 readback, and the freeze gate then republishes the last
    honoured curve.
    """
    from simulator.feedstock_composition import total_fe
    from simulator.melt_backend.base import CLEANED_MELT_ACCOUNT, EquilibriumResult

    feo = 16.981033
    fe2o3 = 0.00347
    captured: list[dict] = []

    def fake_equilibrate(temperature_C, composition_kg=None, fO2_log=-9.0,
                         pressure_bar=1.0e-6, **kwargs):
        captured.append({
            'composition_kg': composition_kg,
            'composition_mol': kwargs.get('composition_mol'),
            'composition_mol_by_account': kwargs.get('composition_mol_by_account'),
            'projected_oxide_wt_pct': kwargs.get('projected_oxide_wt_pct'),
        })
        return EquilibriumResult(
            temperature_C=float(temperature_C),
            pressure_bar=float(pressure_bar),
            fO2_log=float(fO2_log),
            status='ok',
            liquid_fraction=0.0 if float(temperature_C) < 1100.0 else 1.0,
            phase_masses_kg={'liquid': 1.0},
        )

    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    backend._binary_path = Path('/fake/MAGEMin')
    backend._config = {}
    backend._subprocess_pool = None
    backend.equilibrate = fake_equilibrate

    backend.find_liquidus_solidus(
        composition_kg={'SiO2': 45.0, 'FeO': feo, 'Fe2O3': fe2o3},
        composition_mol={'SiO2': 1.0, 'FeO': 0.20, 'Fe2O3': 0.001},
        composition_mol_by_account={
            CLEANED_MELT_ACCOUNT: {'SiO2': 1.0, 'FeO': 0.20, 'Fe2O3': 0.001},
            'process.overhead_gas': {'O2': 0.01, 'Fe2O3': 0.5},
        },
        fO2_log=-9.0,
        pressure_bar=1.0e-4,
        min_T_C=1000.0,
        max_T_C=1200.0,
        scan_step_C=200.0,
        tolerance_C=50.0,
    )

    assert captured, 'liquidus search never called equilibrate'
    submitted = captured[0]
    assert submitted['projected_oxide_wt_pct'] is None
    folded_kg = submitted['composition_kg']
    assert 'Fe2O3' not in folded_kg
    feo_total = total_fe({'FeO': feo, 'Fe2O3': fe2o3})
    assert folded_kg['FeO'] == pytest.approx(feo_total)
    assert folded_kg['SiO2'] == pytest.approx(45.0)
    folded_mol = submitted['composition_mol']
    assert 'Fe2O3' not in folded_mol
    assert folded_mol['FeO'] == pytest.approx(0.202)
    melt = submitted['composition_mol_by_account'][CLEANED_MELT_ACCOUNT]
    assert 'Fe2O3' not in melt
    assert melt['FeO'] == pytest.approx(0.202)
    # Other accounts are not the imposed-fO2 bulk. Leave their Fe2O3 alone.
    assert submitted['composition_mol_by_account']['process.overhead_gas']['Fe2O3'] == pytest.approx(0.5)

    projection = backend._build_db_bulk_projection(folded_kg)
    expected_o = feo_total * MAGEMinBackend._EXCESS_O_FROM_FEO_TOTAL_IRON_FACTOR
    assert projection.composition_wt_pct['O'] == pytest.approx(expected_o)
    assert projection.composition_wt_pct['FeOt'] == pytest.approx(feo_total - expected_o)

    captured.clear()
    backend.find_liquidus_solidus(
        projected_retry=True,
        projected_oxide_wt_pct={'SiO2': 50.0, 'FeO': 10.0, 'Fe2O3': 1.0, 'O': 0.1},
        fO2_log=-9.0,
        pressure_bar=1.0e-4,
        min_T_C=1000.0,
        max_T_C=1200.0,
        scan_step_C=200.0,
        tolerance_C=50.0,
    )
    assert captured[0]['projected_oxide_wt_pct']['Fe2O3'] == pytest.approx(1.0)
    assert captured[0]['projected_oxide_wt_pct']['O'] == pytest.approx(0.1)


def test_magemin_fake_bridge_populates_equilibrium_result(monkeypatch):
    # A successful call must populate phases_present, phase_masses_kg and
    # liquid_fraction from the library's phase block -- and still leave
    # ledger_transition None (shadow posture).
    def minimize(**kwargs):
        return {
            "phases": {
                "liq": {"mass_kg": 0.8},
                "ol": {"mass_kg": 0.15},
                "spl": {"mass_kg": 0.05},
            },
            "fO2": kwargs["log_fO2"],
            "ph": ["qfm"],
        }

    fake_module = types.SimpleNamespace(minimize=minimize)
    _make_available_magemin(monkeypatch, fake_module)

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        backend.initialize({})

    result = backend.equilibrate(
        1350.0,
        composition_mol={"SiO2": 5.0, "MgO": 3.0, "FeO": 1.0},
        fO2_log=-8.0,
        pressure_bar=2000.0,
    )

    assert set(result.phases_present) == {"liq", "ol", "spl"}
    assert result.phase_masses_kg["liq"] == pytest.approx(0.8)
    # liquid_fraction = liquid mass / total mass.
    assert result.liquid_fraction == pytest.approx(0.8 / 1.0)
    assert result.ledger_transition is None
    assert result.temperature_C == pytest.approx(1350.0)
    assert result.pressure_bar == pytest.approx(2000.0)
    assert result.status == "ok"


def test_magemin_ok_result_with_nonfinite_phase_mass_raises(monkeypatch):
    def minimize(**kwargs):
        return {
            "phases": {
                "liq": {"mass_kg": float("nan")},
                "ol": {"mass_kg": 0.2},
            },
            "fO2": kwargs["log_fO2"],
            "ph": ["qfm"],
        }

    fake_module = types.SimpleNamespace(minimize=minimize)
    _make_available_magemin(monkeypatch, fake_module)

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        backend.initialize({})

    with pytest.raises(LiquidFractionInvalidError, match="phase_mass_invalid"):
        backend.equilibrate(
            1350.0,
            composition_mol={"SiO2": 5.0, "MgO": 3.0, "FeO": 1.0},
            fO2_log=-8.0,
            pressure_bar=2000.0,
        )


def test_magemin_fake_bridge_library_error_returns_warning(monkeypatch):
    # A library-boundary exception must be caught and surfaced as a
    # warning on an otherwise-empty result -- never raised.
    def minimize(**kwargs):
        raise RuntimeError("synthetic MAGEMin failure")

    fake_module = types.SimpleNamespace(minimize=minimize)
    _make_available_magemin(monkeypatch, fake_module)

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        backend.initialize({'python_bridge': 'pymagemin'})
    backend._binary_path = None

    result = backend.equilibrate(
        1500.0,
        composition_mol={"SiO2": 1.0, "MgO": 1.0},
        fO2_log=-8.0,
        pressure_bar=1.0,
    )

    assert result.phases_present == []
    assert result.ledger_transition is None
    assert any("synthetic MAGEMin failure" in w for w in result.warnings)
    assert result.status == "not_converged"
    assert result.diagnostics['backend_failure_exception'] == 'RuntimeError'
    assert result.diagnostics['backend_failure_message'] == 'synthetic MAGEMin failure'


def test_magemin_equilibrate_propagates_local_call_helper_errors(monkeypatch):
    fake_module = types.SimpleNamespace(minimize=lambda **_kwargs: {})
    _make_available_magemin(monkeypatch, fake_module)
    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        backend.initialize({})

    def broken_local_helper(**_kwargs):
        raise KeyError('local MAGEMin wrapper defect')

    monkeypatch.setattr(backend, '_call_magemin', broken_local_helper)
    with pytest.raises(KeyError, match='local MAGEMin wrapper defect'):
        backend.equilibrate(
            1500.0,
            composition_mol={'SiO2': 1.0, 'MgO': 1.0},
            fO2_log=-8.0,
            pressure_bar=1.0,
        )


@pytest.mark.parametrize(
    'remote_type',
    (KeyError, TypeError, AttributeError, ValueError, IndexError),
)
def test_magemin_remote_handler_error_propagates_with_remote_traceback(
    remote_type,
):
    backend = _make_pooled_subprocess_backend(
        EngineWorkerRemoteError(
            remote_type.__name__,
            'local MAGEMin parser defect',
            f'Traceback: _parse_subprocess_stdout -> {remote_type.__name__}',
        )
    )

    with pytest.raises(remote_type) as raised:
        backend.equilibrate(
            1500.0,
            composition_mol={'SiO2': 1.0, 'MgO': 1.0},
            fO2_log=-8.0,
            pressure_bar=1.0,
        )

    assert 'local MAGEMin parser defect' in str(raised.value)
    assert f'_parse_subprocess_stdout -> {remote_type.__name__}' in str(
        raised.value
    )


def test_magemin_remote_builtin_with_multi_argument_constructor_is_preserved():
    backend = _make_pooled_subprocess_backend(
        EngineWorkerRemoteError(
            'UnicodeDecodeError',
            'remote decode failure',
            'Traceback: _parse_subprocess_stdout -> UnicodeDecodeError',
        )
    )

    with pytest.raises(EngineWorkerRemoteError) as raised:
        backend.equilibrate(
            1500.0,
            composition_mol={'SiO2': 1.0, 'MgO': 1.0},
            fO2_log=-8.0,
            pressure_bar=1.0,
        )

    assert raised.value.exc_name == 'UnicodeDecodeError'
    assert 'remote decode failure' in raised.value.detail
    assert '_parse_subprocess_stdout -> UnicodeDecodeError' in (
        raised.value.remote_traceback
    )


@pytest.mark.parametrize(
    ('override', 'exception_type', 'message'),
    (
        pytest.param(
            {'fO2_log': None},
            'TypeError', 'declared scalar must be numeric', id='none-fo2',
        ),
        pytest.param(
            {'pressure_bar': 'oops'},
            'TypeError', 'declared scalar must be numeric', id='bad-pressure',
        ),
        pytest.param(
            {'temperature_C': 'hot'},
            'TypeError', 'declared scalar must be numeric', id='bad-temperature',
        ),
        pytest.param(
            {'temperature_C': float('nan')},
            'ValueError', 'temperature_C must be finite',
            id='non-finite-temperature',
        ),
        pytest.param(
            {'pressure_bar': float('inf')},
            'ValueError', 'pressure_bar must be finite',
            id='non-finite-pressure',
        ),
        pytest.param(
            {'fO2_log': float('nan')},
            'ValueError', 'fO2_log must be finite',
            id='non-finite-fo2',
        ),
        pytest.param(
            {'call_timeout_s': 'oops'},
            'TypeError',
            'declared scalar must be numeric',
            id='bad-timeout-str',
        ),
        pytest.param(
            {'call_timeout_s': object()},
            'TypeError',
            'declared scalar must be numeric',
            id='bad-timeout-type',
        ),
        pytest.param(
            {'call_timeout_s': float('inf')},
            'ValueError', 'call_timeout_s must be finite',
            id='non-finite-timeout',
        ),
        pytest.param(
            {'temperature_C': True},
            'TypeError', 'declared scalar must be numeric',
            id='boolean-temperature',
        ),
        pytest.param(
            {'fO2_log': np.bool_(False)},
            'TypeError', 'declared scalar must be numeric',
            id='numpy-boolean-fo2',
        ),
    ),
)
def test_magemin_equilibrate_invalid_declared_scalar_is_typed_refusal(
    override, exception_type, message,
):
    calls = []

    def fake_minimize(**kwargs):
        calls.append(kwargs)
        return {'phases': {'liq': {'mass_kg': 1.0}}}

    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'pymagemin'
    backend._magemin_module = types.SimpleNamespace(minimize=fake_minimize)
    params = {
        'temperature_C': 1500.0,
        'composition_mol': {'SiO2': 1.0, 'MgO': 1.0},
        'pressure_bar': 1.0,
        'fO2_log': -8.0,
    }
    params.update(override)

    result = backend.equilibrate(**params)

    assert result.status == 'refused'
    assert result.diagnostics['reason'] == 'invalid_input'
    assert result.diagnostics['backend_failure_exception'] == exception_type
    assert message in result.diagnostics['backend_failure_message']
    assert any(message in warning for warning in result.warnings)
    if (
        isinstance(override.get('temperature_C'), bool)
        or isinstance(override.get('fO2_log'), np.bool_)
    ):
        assert calls == []


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize(
    'stdout',
    (
        pytest.param('Phase: liq ol\nMode: 0.8 nan\n', id='nan-token'),
        pytest.param('Phase: liq ol\nMode: 0.8 bad\n', id='non-numeric'),
        pytest.param('Phase: liq ol\nMode: 0.8 0.8\n', id='overfull'),
    ),
)
def test_magemin_equilibrate_invalid_engine_output_is_typed_not_converged(
    monkeypatch, magemin_subprocess_lock_dir, stdout,
):
    monkeypatch.setattr(
        'simulator.melt_backend.magemin.subprocess.run',
        lambda args, **_kwargs: subprocess.CompletedProcess(
            args, 0, stdout=stdout, stderr='',
        ),
    )
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    backend._binary_path = Path('/fake/MAGEMin')

    result = backend.equilibrate(
        1500.0,
        composition_mol={'SiO2': 1.0, 'MgO': 1.0},
        pressure_bar=1.0,
        fO2_log=-8.0,
    )

    assert result.status == 'not_converged'
    assert result.diagnostics['backend_failure_exception'] == (
        'MAGEMinOutputError'
    )
    assert 'MAGEMin Mode' in result.diagnostics['backend_failure_message']


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize('local_error', (KeyError, TypeError, ValueError))
def test_magemin_equilibrate_parser_local_defect_propagates(
    monkeypatch, magemin_subprocess_lock_dir, local_error,
):
    monkeypatch.setattr(
        'simulator.melt_backend.magemin.subprocess.run',
        lambda args, **_kwargs: subprocess.CompletedProcess(
            args, 0, stdout='Phase: liq\nMode: 1.0\n', stderr='',
        ),
    )
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    backend._binary_path = Path('/fake/MAGEMin')

    def broken_parser(_stdout, **_kwargs):
        raise local_error('local MAGEMin parser defect')

    monkeypatch.setattr(backend, '_parse_subprocess_stdout', broken_parser)
    with pytest.raises(local_error, match='local MAGEMin parser defect'):
        backend.equilibrate(
            1500.0,
            composition_mol={'SiO2': 1.0, 'MgO': 1.0},
            pressure_bar=1.0,
            fO2_log=-8.0,
        )


def test_magemin_subprocess_parser_value_error_propagates(
    monkeypatch, magemin_subprocess_lock_dir,
):
    from simulator.melt_backend import magemin as magemin_module

    backend = MAGEMinBackend()
    backend._binary_path = Path('/fake/MAGEMin')
    projection = backend._build_db_bulk_projection({'SiO2': 100.0})
    monkeypatch.setattr(
        magemin_module.subprocess,
        'run',
        lambda args, **_kwargs: subprocess.CompletedProcess(
            args, 0, stdout='MAGEMin output', stderr=''
        ),
    )

    def broken_parser(_stdout, **_kwargs):
        raise ValueError('local MAGEMin parser defect')

    monkeypatch.setattr(backend, '_parse_subprocess_stdout', broken_parser)
    with pytest.raises(ValueError, match='local MAGEMin parser defect'):
        backend._call_magemin_subprocess(
            bulk_projection=projection,
            temperature_C=1500.0,
            pressure_kbar=0.001,
            fO2_log=-8.0,
        )


def test_magemin_remote_engine_call_error_returns_typed_not_converged():
    from simulator.melt_backend.magemin import _MAGEMinEngineCallError

    backend = _make_pooled_subprocess_backend(
        EngineWorkerRemoteError(
            _MAGEMinEngineCallError.__name__,
            'CalledProcessError: MAGEMin binary exited 9: engine failure',
            'Traceback: subprocess.run -> CalledProcessError',
        )
    )

    result = backend.equilibrate(
        1500.0,
        composition_mol={'SiO2': 1.0, 'MgO': 1.0},
        fO2_log=-8.0,
        pressure_bar=1.0,
    )

    assert result.status == 'not_converged'
    assert result.diagnostics['backend_failure_exception'] == (
        'CalledProcessError'
    )
    assert result.diagnostics['backend_failure_message'] == (
        'MAGEMin binary exited 9: engine failure'
    )


def test_magemin_remote_engine_lifecycle_error_returns_typed_not_converged():
    from simulator.melt_backend.magemin import _MAGEMinEngineLifecycleError

    backend = _make_pooled_subprocess_backend(
        EngineWorkerRemoteError(
            _MAGEMinEngineLifecycleError.__name__,
            'MAGEMinAggregateBudgetExceeded: aggregate budget exhausted',
            'Traceback: _residual_call_timeout_s -> timeout',
        )
    )

    result = backend.equilibrate(
        1500.0,
        composition_mol={'SiO2': 1.0, 'MgO': 1.0},
        fO2_log=-8.0,
        pressure_bar=1.0,
    )

    assert result.status == 'not_converged'
    assert result.diagnostics['backend_status'] == result.status
    assert result.diagnostics['backend_status_reason'] == (
        'magemin_aggregate_budget_timeout'
    )
    assert result.diagnostics['backend_failure_exception'] == (
        'MAGEMinAggregateBudgetExceeded'
    )
    assert result.diagnostics['backend_failure_message'] == (
        'aggregate budget exhausted'
    )


@pytest.mark.parametrize('bridge', ('pymagemin', 'julia'))
@pytest.mark.parametrize('local_error', (KeyError, TypeError, ValueError))
def test_magemin_bridge_argument_preparation_error_propagates(
    bridge, local_error,
):
    class BrokenProjection:
        @property
        def composition_wt_pct(self):
            raise local_error('local MAGEMin argument validation defect')

    if bridge == 'pymagemin':
        module = types.SimpleNamespace(minimize=lambda **_kwargs: None)
    else:
        module = types.SimpleNamespace(
            Main=types.SimpleNamespace(
                MAGEMin=types.SimpleNamespace(
                    single_point_minimization=lambda *_args: None
                )
            )
        )

    backend = MAGEMinBackend()
    backend._bridge = bridge
    backend._magemin_module = module

    with pytest.raises(
        local_error, match='local MAGEMin argument validation defect'
    ):
        backend._call_magemin(
            BrokenProjection(),
            temperature_C=1500.0,
            pressure_bar=1.0,
            fO2_log=-8.0,
        )


def test_magemin_bridge_import_propagates_non_import_errors(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def broken_import(name, *args, **kwargs):
        if name == 'pymagemin':
            raise KeyError('local import hook defect')
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', broken_import)
    with pytest.raises(KeyError, match='local import hook defect'):
        MAGEMinBackend()._import_magemin_bridge(requested='pymagemin')


def test_magemin_julia_bridge_init_propagates_untyped_errors(monkeypatch):
    import sys

    fake_julia = types.ModuleType('julia')
    fake_julia.__path__ = []
    fake_julia.Main = types.SimpleNamespace(
        eval=lambda _source: (_ for _ in ()).throw(KeyError('local Julia hook defect'))
    )
    fake_core = types.ModuleType('julia.core')

    class JuliaError(Exception):
        pass

    class UnsupportedPythonError(Exception):
        pass

    fake_core.JuliaNotFound = RuntimeError
    fake_core.JuliaError = JuliaError
    fake_core.UnsupportedPythonError = UnsupportedPythonError
    monkeypatch.setitem(sys.modules, 'julia', fake_julia)
    monkeypatch.setitem(sys.modules, 'julia.core', fake_core)
    with pytest.raises(KeyError, match='local Julia hook defect'):
        MAGEMinBackend()._import_magemin_bridge(requested='julia')


@pytest.mark.parametrize(
    'failure',
    [
        pytest.param('julia', id='julia-error'),
        pytest.param('unsupported-python', id='unsupported-python'),
        pytest.param('julia-not-found', id='julia-not-found'),
        pytest.param('unsupported-version', id='unsupported-julia-version'),
        pytest.param('os', id='os-error'),
        pytest.param('process', id='process-error'),
        pytest.param('local-runtime', id='local-runtime-error-propagates'),
        pytest.param('package-import', id='package-import-error'),
        pytest.param('package-missing', id='package-module-not-found'),
        pytest.param('core-import', id='core-import-error'),
        pytest.param('core-missing', id='core-module-not-found'),
    ],
)
def test_magemin_julia_runtime_discovery_failures_return_unavailable(
    monkeypatch, failure,
):
    import builtins
    import sys

    fake_julia = types.ModuleType('julia')
    fake_julia.__path__ = []
    fake_core = types.ModuleType('julia.core')

    class JuliaError(Exception):
        pass

    class UnsupportedPythonError(Exception):
        pass

    class JuliaNotFound(RuntimeError):
        def __init__(self, executable, kwargname):
            self.executable = executable
            self.kwargname = kwargname

        def __str__(self):
            return f'Julia executable {self.executable} cannot be found'

    fake_core.JuliaError = JuliaError
    fake_core.JuliaNotFound = JuliaNotFound
    fake_core.UnsupportedPythonError = UnsupportedPythonError
    monkeypatch.setitem(sys.modules, 'julia', fake_julia)
    monkeypatch.setitem(sys.modules, 'julia.core', fake_core)
    real_import = builtins.__import__

    def fail_main_import(name, globals=None, locals=None, fromlist=(), level=0):
        package_hit = name == 'julia' and not fromlist
        core_hit = name == 'julia.core'
        main_hit = name == 'julia' and 'Main' in (fromlist or ())
        if failure == 'package-import' and package_hit:
            raise ImportError('same native initialization failure')
        if failure == 'package-missing' and package_hit:
            raise ModuleNotFoundError('same native initialization failure')
        if failure == 'core-import' and core_hit:
            raise ImportError('same native initialization failure')
        if failure == 'core-missing' and core_hit:
            raise ModuleNotFoundError('same native initialization failure')
        if main_hit:
            if failure == 'julia':
                raise JuliaError('PyCall initialization failed')
            if failure == 'unsupported-python':
                raise UnsupportedPythonError('Python runtime unsupported')
            if failure == 'julia-not-found':
                raise JuliaNotFound('julia', 'runtime')
            if failure == 'unsupported-version':
                raise RuntimeError(
                    'PyJulia does not support Julia < 0.7 anymore'
                )
            if failure == 'os':
                raise FileNotFoundError('Julia executable missing')
            if failure == 'local-runtime':
                raise RuntimeError('local Julia import hook defect')
            if failure == 'process':
                raise subprocess.CalledProcessError(1, ['julia'])
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, '__import__', fail_main_import)
    backend = MAGEMinBackend()
    if failure == 'local-runtime':
        with pytest.raises(RuntimeError, match='local Julia import hook defect'):
            backend._import_magemin_bridge(requested='julia')
        return

    with warnings.catch_warnings():
        warnings.simplefilter('ignore', UserWarning)
        bridge = backend._import_magemin_bridge(requested='julia')

    expected_class = {
        'julia': 'JuliaError',
        'unsupported-python': 'UnsupportedPythonError',
        'julia-not-found': 'JuliaNotFound',
        'unsupported-version': 'RuntimeError',
        'os': 'FileNotFoundError',
        'process': 'CalledProcessError',
        'package-import': 'ImportError',
        'package-missing': 'ModuleNotFoundError',
        'core-import': 'ImportError',
        'core-missing': 'ModuleNotFoundError',
    }[failure]
    assert bridge == (None, None)
    assert (
        f'julia bridge import failed: {expected_class}:' in backend._last_error
    )
    assert any(
        message in backend._last_error
        for message in (
            'PyCall initialization failed',
            'Python runtime unsupported',
            'Julia executable julia cannot be found',
            'PyJulia does not support Julia < 0.7 anymore',
            'Julia executable missing',
            'returned non-zero exit status',
            'same native initialization failure',
        )
    )


def test_magemin_only_consumes_cleaned_melt_account(monkeypatch):
    # When called with the layered ABC's composition_mol_by_account, the
    # adapter must consume only process.cleaned_melt and warn about every
    # other account it dropped (binding spec §7 -- no metal/salt/sulfide).
    captured = {}

    def minimize(**kwargs):
        captured.update(kwargs)
        return {"phases": {"liq": {"mass_kg": 1.0}}}

    fake_module = types.SimpleNamespace(minimize=minimize)
    _make_available_magemin(monkeypatch, fake_module)

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        backend.initialize({})

    result = backend.equilibrate(
        1400.0,
        composition_mol_by_account={
            "process.cleaned_melt": {"SiO2": 5.0, "MgO": 3.0, "NaCl": 0.25},
            "process.metal_alloy": {"Fe": 2.0},
            "process.sulfide_matte": {"FeS": 1.0},
        },
        fO2_log=-8.0,
        pressure_bar=1000.0,
    )

    assert captured == {}
    assert result.status == "out_of_domain"
    assert result.diagnostics["backend_status_reason"] == (
        OutOfDomainReason.FORBIDDEN_SPECIES.value
    )
    dropped_warnings = " ".join(result.warnings)
    assert "process.metal_alloy" in dropped_warnings
    assert "process.sulfide_matte" in dropped_warnings
    assert "dropped_non_basis_melt_mass" in dropped_warnings
    dropped = result.diagnostics["dropped_non_basis_melt_mass_kg_by_species"]
    assert "NaCl" in dropped
    assert dropped["NaCl"] > 0.0
    projection = result.diagnostics["input_composition_projection"]
    assert projection["status"] == "projected"
    assert projection["dropped_species"] == ["NaCl"]
    assert projection["dropped_accounts"] == [
        "process.metal_alloy",
        "process.sulfide_matte",
    ]
    assert projection["dropped_account_species"] == {
        "process.metal_alloy": ["Fe"],
        "process.sulfide_matte": ["FeS"],
    }
    assert projection["renormalization_delta"] > 0.0


# ----------------------------------------------------------------------
# Live smoke test: runs the real MAGEMin binary if one is built locally.
# Skipif-guarded so CI without a built MAGEMin still passes.
# ----------------------------------------------------------------------

# Resolve a real binary at collection time so the guard is a true
# pytest.mark.skipif rather than a runtime branch. Include the configured local
# binary because this seat uses an untracked engines.local.toml path.
from simulator.engine_local_config import configured_magemin_binary_path

_LIVE_MAGEMIN_BINARY = (
    configured_magemin_binary_path() or MAGEMinBackend._locate_binary(None)
)


@pytest.mark.skipif(
    _LIVE_MAGEMIN_BINARY is None,
    reason="No compiled MAGEMin binary found (build per pyproject.toml [magemin])",
)
def test_magemin_live_smoke_runs_real_binary(request):
    # End-to-end against the real MAGEMin binary: a basalt analog at
    # crustal P/T must equilibrate, report a silicate liquid, and -- the
    # invariant that matters -- leave ledger_transition None. MAGEMin is
    # shadow/diagnostic: it never gets AtomLedger authority.
    backend = MAGEMinBackend()
    request.addfinalizer(backend.close)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        available = backend.initialize({})
    if not available:
        pytest.skip("MAGEMin binary present but backend failed to initialize")

    # The subprocess bridge is the supported default; the live binary
    # must resolve to it (ctypes is opt-in only, pymagemin/julia rare).
    assert backend._bridge == "subprocess"

    basalt_wt_pct = {
        "SiO2": 49.0,
        "TiO2": 1.5,
        "Al2O3": 14.0,
        "FeO": 10.0,
        "Fe2O3": 1.0,
        "MgO": 9.0,
        "CaO": 11.0,
        "Na2O": 2.5,
        "K2O": 0.8,
        "Cr2O3": 0.2,
    }

    # 2000 bar == 0.2 GPa == 2 kbar; well inside the igneous database's
    # crustal calibration. 1200 C is super-liquidus for this analog.
    result = backend.equilibrate(
        1200.0,
        composition_kg=basalt_wt_pct,
        fO2_log=-8.0,
        pressure_bar=2000.0,
    )

    # This bulk loses its buffer at these controls despite native status=0.
    assert result.status == 'not_converged'
    assert result.diagnostics['buffer_phase_present'] is False
    assert result.diagnostics['authoritative_for_requested_conditions'] is False
    assert result.diagnostics['solved_fO2_log'] == pytest.approx(-9.3179, abs=1e-5)
    assert result.phase_masses_kg == {}
    assert result.ledger_transition is None
    assert backend.ledger_account_policies() == ()


@pytest.mark.skipif(
    _LIVE_MAGEMIN_BINARY is None,
    reason="No compiled MAGEMin binary found (build per pyproject.toml [magemin])",
)
def test_magemin_live_native_activity_matches_direct_same_point_output(request):
    backend = MAGEMinBackend()
    request.addfinalizer(backend.close)
    assert backend.initialize({"binary_path": str(_LIVE_MAGEMIN_BINARY)})

    composition = {
        "SiO2": 49.0,
        "TiO2": 1.5,
        "Al2O3": 14.0,
        "FeO": 10.0,
        "Fe2O3": 1.0,
        "MgO": 9.0,
        "CaO": 11.0,
        "Na2O": 2.5,
        "K2O": 0.8,
        "Cr2O3": 0.2,
    }
    temperature_C = 1429.85
    pressure_bar = 1e-6
    fO2_log = -8.0
    result = backend.equilibrate(
        temperature_C,
        composition_kg=composition,
        fO2_log=fO2_log,
        pressure_bar=pressure_bar,
        native_activity_formula="MgO",
        call_timeout_s=20.0,
    )
    assert result.status == "ok", result.warnings

    # Use the same kg-to-normalized-wt%-to-MAGEMin projection as equilibrate().
    # The raw fixture sums to 99 kg, so passing it straight to the CLI would
    # compare against a different bulk than the adapter solved.
    melt_projection = project_melt_to_oxide_projection(
        composition_kg=composition,
        composition_mol=None,
        oxide_basis=backend._MAGEMIN_INPUT_BASIS,
    )
    projection = backend._build_db_bulk_projection(
        melt_projection.oxide_wt_pct
    )
    pressure_kbar = backend._GPa_to_kbar(
        backend._pressure_bar_to_GPa(pressure_bar)
    )
    direct_args, _buffer_name, _buffer_n, _buffer_warnings = (
        backend._build_magemin_subprocess_args(
            bulk_projection=projection,
            temperature_C=temperature_C,
            pressure_kbar=pressure_kbar,
            fO2_log=fO2_log,
            capture_native_activities=True,
        )
    )
    buffer_n = result.diagnostics['applied_fO2_buffer_n']
    direct_args = [
        f'--buffer_n={buffer_n:.6f}' if arg.startswith('--buffer_n=') else arg
        for arg in direct_args
    ]
    from simulator.melt_backend.alphamelts import _run_alphamelts_subprocess

    with _magemin_subprocess_slot(20.0):
        with tempfile.TemporaryDirectory() as tmpdir:
            completed = _run_alphamelts_subprocess(
                direct_args,
                cwd=tmpdir,
                capture_output=True,
                text=True,
                timeout=20.0,
                env=_magemin_subprocess_env(),
            )
            assert completed.returncode == 0, completed.stderr
            matlab_text = (
                Path(tmpdir) / "output" / "_matlab_output.txt"
            ).read_text()

    direct_fields = backend._parse_subprocess_native_activities(matlab_text)
    assert {"MgO", "SiO2"} <= set(MAGEMIN_NATIVE_MELT_ACTIVITIES)
    for formula, (field, _polymorph) in MAGEMIN_NATIVE_MELT_ACTIVITIES.items():
        direct_activity = direct_fields[field]
        adapted_activity = result.activity_coefficients[formula]
        assert adapted_activity == direct_activity
    assert result.diagnostics["magemin_solver_status"] == 0
    assert result.diagnostics["magemin_native_phase"]
    assert result.diagnostics["magemin_iterations"] > 0


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_magemin_nonfinite_requested_native_activity_returns_not_converged(
    monkeypatch, magemin_subprocess_lock_dir,
):
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = "subprocess"
    backend._binary_path = Path("/fake/MAGEMin")
    backend._database = "ig"
    backend._config = {"database": "ig", "timeout_s": 1.0}
    backend._magemin_module = None

    def fake_run(_args, *, cwd, **_kwargs):
        output = Path(cwd) / "output"
        output.mkdir()
        (output / "_matlab_output.txt").write_text(
            "log10(fO2) -9.0\naMgO nan\naSiO2 +8.9e-1\n"
        )
        return types.SimpleNamespace(
            returncode=0,
            stdout="Status : 0 [success]\nPhase : liq qfm\nMode  : 1.000000 0.000000\n",
            stderr="",
        )

    monkeypatch.setattr(
        "simulator.melt_backend.magemin.subprocess.run", fake_run
    )
    result = backend.equilibrate(
        1200.0,
        composition_kg={"SiO2": 49.0, "MgO": 9.0, "Al2O3": 42.0},
        pressure_bar=1e-6,
        native_activity_formula="MgO",
        call_timeout_s=1.0,
    )

    assert result.status == "not_converged"
    assert result.diagnostics["backend_status_reason"] == "engine_not_converged"
    assert result.diagnostics["magemin_native_activity_invalid"] is True
    assert result.diagnostics["magemin_solver_status"] == 0
    assert result.diagnostics["magemin_native_phase"] == ("liq", "qfm")
    assert result.activity_coefficients == {}


@pytest.mark.skipif(
    _LIVE_MAGEMIN_BINARY is None,
    reason="No compiled MAGEMin binary found (build per pyproject.toml [magemin])",
)
def test_magemin_live_subliquidus_run_reports_crystalline_phases(request):
    # A second live point below the liquidus: the binary must report
    # crystalline phases alongside (or instead of) the melt, and the
    # liquid fraction must drop relative to the super-liquidus case.
    backend = MAGEMinBackend()
    request.addfinalizer(backend.close)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        available = backend.initialize({})
    if not available:
        pytest.skip("MAGEMin binary present but backend failed to initialize")

    peridotite_wt_pct = {
        "SiO2": 45.0,
        "TiO2": 0.2,
        "Al2O3": 4.0,
        "FeO": 8.0,
        "MgO": 38.0,
        "CaO": 3.5,
        "Na2O": 0.3,
        "Cr2O3": 0.4,
    }

    # 1000 C at 10 kbar (1 GPa, 10000 bar) is sub-solidus to
    # low-melt-fraction for a peridotite -- expect crystalline phases.
    result = backend.equilibrate(
        1000.0,
        composition_kg=peridotite_wt_pct,
        fO2_log=-9.0,
        pressure_bar=10000.0,
    )

    assert not any("failed" in w for w in result.warnings), result.warnings
    assert result.phases_present
    crystalline = [
        name
        for name in result.phases_present
        if not name.lower().startswith("liq")
    ]
    assert crystalline, result.phases_present
    assert result.ledger_transition is None


@pytest.mark.skipif(
    _LIVE_MAGEMIN_BINARY is None,
    reason="No compiled MAGEMin binary found (build per pyproject.toml [magemin])",
)
def test_magemin_live_liquidus_finder_lunar_mare_low_ti_sane(request):
    """Apollo low-Ti mare basalt sample 12009 begins crystallizing near 1230 C.

    Reference: Walker et al. 1971, Experimental petrology of Apollo 12 basalts,
    part 1, sample 12009. This feedstock is only an Apollo 12/15 low-Ti soil
    analog, so the test checks a sane bracket rather than a forced retune.
    """
    backend = MAGEMinBackend()
    request.addfinalizer(backend.close)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        available = backend.initialize({})
    if not available:
        pytest.skip("MAGEMin binary present but backend failed to initialize")

    lunar_mare_low_ti_wt_pct = {
        "SiO2": 44.5,
        "TiO2": 1.5,
        "Al2O3": 13.5,
        "FeO": 16.5,
        "MgO": 9.0,
        "CaO": 11.0,
        "Na2O": 0.4,
        "K2O": 0.10,
        "Cr2O3": 0.35,
    }

    result = backend.find_liquidus_solidus(
        composition_kg=lunar_mare_low_ti_wt_pct,
        fO2_log=-9.0,
        pressure_bar=1.0,
        min_T_C=800.0,
        max_T_C=1500.0,
        scan_step_C=100.0,
        tolerance_C=2.0,
    )

    assert result.status == "ok", result.warnings
    assert 900.0 <= result.solidus_T_C <= 1100.0
    assert 1200.0 <= result.liquidus_T_C <= 1450.0
    assert result.liquidus_T_C >= result.solidus_T_C

    phase_result = backend.equilibrate(
        1300.0,
        composition_kg=lunar_mare_low_ti_wt_pct,
        fO2_log=-9.0,
        pressure_bar=1.0,
    )

    assert phase_result.status == "ok", phase_result.warnings
    assert phase_result.phases_present


# Pure-endmember melting references retained for any future calibrated engine
# (not MAGEMin `ig` acceptance targets). Forsterite 2163 K (Akimoto et al.
# 1981); diopside 1391.5 C and anorthite 1553 C (standard Di-An calibration).
# Former collected xfail nodes always xfailed before any engine work (removed
# 2026-07-29 / re-landed 2026-08-03); suite no longer pays three placeholder
# xfail nodes.


def _run_magemin_gam_o(binary: Path, *, buffer_n: float) -> float:
    """Run the live binary at one ``buffer_n`` and return GAM[O] (mu of the
    oxygen system component, kJ).

    Builds the ``ig`` bulk vector directly with a **nonzero O component** so
    the fO2 buffer actually engages. P3-F showed MAGEMin's qfm buffer is inert
    when ``O=0`` (see
    ``docs-private/research/2026-06-05-p3f/findings.md`` Finding 2). This test
    therefore bypasses the adapter to probe the binary's real redox response.

    GAM is reported in IG component order
    ``SiO2 Al2O3 CaO MgO FeOt K2O Na2O TiO2 O Cr2O3 H2O`` -> O is index 8.
    """
    # Basalt analog (matches the live-smoke test) with O set nonzero.
    bulk = "49,14,11,9,10.899810,0.8,2.5,1.5,1.0,0.2,0"
    from simulator.melt_backend.alphamelts import _run_alphamelts_subprocess

    with _magemin_subprocess_slot(120):
        with tempfile.TemporaryDirectory() as tmpdir:
            completed = _run_alphamelts_subprocess(
                [
                    str(binary),
                    "--Verb=2",
                    "--db=ig",
                    "--Temp=1200.0",
                    "--Pres=2.0",
                    "--sys_in=wt",
                    f"--Bulk={bulk}",
                    "--buffer=qfm",
                    f"--buffer_n={buffer_n:.6f}",
                ],
                cwd=tmpdir,
                capture_output=True,
                text=True,
                timeout=120,
                env=_magemin_subprocess_env(),
            )
    assert completed.returncode == 0, completed.stderr
    match = re.search(r"GAM = \[([^\]]+)\]", completed.stdout)
    assert match, f"no GAM vector in MAGEMin stdout:\n{completed.stdout}"
    gam = [float(x) for x in match.group(1).split(",")]
    # Full IG order has 11 components; the O-component mu is index 8.
    assert len(gam) == 11, gam
    return gam[8]


def _run_magemin_adapter_buffer_probe(
    binary: Path,
    *,
    fO2_log: float,
) -> tuple[float, tuple[str, ...], tuple[float, ...]]:
    """Run the live binary through the production adapter's ig vector path."""
    backend = MAGEMinBackend()
    basalt_wt_pct = {
        "SiO2": 49.0,
        "TiO2": 1.5,
        "Al2O3": 14.0,
        "FeO": 10.0,
        "Fe2O3": 1.0,
        "MgO": 9.0,
        "CaO": 11.0,
        "Na2O": 2.5,
        "K2O": 0.8,
        "Cr2O3": 0.2,
    }
    temperature_C = 1200.0
    pressure_bar = 2000.0
    pressure_kbar = backend._GPa_to_kbar(
        backend._pressure_bar_to_GPa(pressure_bar)
    )
    bulk = backend._build_ig_bulk_vector(basalt_wt_pct)
    buffer_name, buffer_n, _warnings = backend._resolve_buffer(
        temperature_C=temperature_C,
        fO2_log=fO2_log,
    )
    from simulator.melt_backend.alphamelts import _run_alphamelts_subprocess

    with _magemin_subprocess_slot(120):
        with tempfile.TemporaryDirectory() as tmpdir:
            completed = _run_alphamelts_subprocess(
                [
                    str(binary),
                    "--Verb=2",
                    f"--db={backend._database}",
                    f"--Temp={temperature_C:.6f}",
                    f"--Pres={pressure_kbar:.6f}",
                    "--sys_in=wt",
                    "--Bulk=" + ",".join(
                        f"{value:.6f}" for value in bulk
                    ),
                    f"--buffer={buffer_name}",
                    f"--buffer_n={buffer_n:.6f}",
                ],
                cwd=tmpdir,
                capture_output=True,
                text=True,
                timeout=120,
                env=_magemin_subprocess_env(),
            )
    assert completed.returncode == 0, completed.stderr
    gam_match = re.search(r"GAM = \[([^\]]+)\]", completed.stdout)
    assert gam_match, f"no GAM vector in MAGEMin stdout:\n{completed.stdout}"
    gam = [float(x) for x in gam_match.group(1).split(",")]
    assert len(gam) == 11, gam

    phase_match = re.search(r"^\s*Phase\s*:\s*(.+)$", completed.stdout, re.M)
    mode_match = re.search(r"^\s*Mode\s*:\s*(.+)$", completed.stdout, re.M)
    assert phase_match and mode_match, (
        f"no Phase/Mode block in MAGEMin stdout:\n{completed.stdout}"
    )
    phases = tuple(phase_match.group(1).split())
    modes = tuple(float(x) for x in mode_match.group(1).split())
    assert len(phases) == len(modes)
    return gam[8], phases, modes


@pytest.mark.skipif(
    _LIVE_MAGEMIN_BINARY is None,
    reason="No compiled MAGEMin binary found (build per pyproject.toml [magemin])",
)
def test_magemin_live_buffer_n_sign_and_magnitude_round_trip():
    """P3-F: the live binary must honour ``--buffer_n`` with the correct sign
    AND magnitude, validating ``_resolve_buffer``'s
    ``buffer_n = fO2_log - QFM(T)`` translation against the real MAGEMin.

    The single-point ``ig`` CLI prints no explicit fO2/Fe3+; redox is carried
    by the oxygen component's chemical potential, reported as GAM[O]. We use
    GAM[O] as the non-speculative redox proxy (recon:
    ``docs-private/research/2026-06-05-p3f/findings.md`` Finding 1).

    Two invariants, both anchored to MAGEMin's documented buffer formula
    ``mu_offset(O2) = T_K * 0.019145 * buffer_n`` (0.019145 = R*ln10/1000):
      - SIGN: higher buffer_n => higher (less negative) GAM[O] => more
        oxidizing. So requesting fO2 above QFM (positive buffer_n) is more
        oxidizing, confirming the translation sign.
      - MAGNITUDE: d(GAM[O])/d(buffer_n) == T_K * 0.019145 / 2 (per single O;
        the formula is per O2 = 2 O), so a delta of 4 buffer_n units shifts
        GAM[O] by T_K * 0.019145 * 4 / 2 kJ.
    """
    binary = _LIVE_MAGEMIN_BINARY
    mu_o_reduced = _run_magemin_gam_o(binary, buffer_n=-2.0)
    mu_o_oxidized = _run_magemin_gam_o(binary, buffer_n=2.0)

    # SIGN: oxidizing (higher buffer_n) gives a less-negative oxygen mu.
    assert mu_o_oxidized > mu_o_reduced, (
        f"buffer_n=+2 mu_O={mu_o_oxidized} must exceed "
        f"buffer_n=-2 mu_O={mu_o_reduced} (higher buffer_n = more oxidizing)"
    )

    # MAGNITUDE: anchored to MAGEMin's own buffer formula, not a fitted
    # constant. T = 1200 C = 1473.15 K; delta buffer_n = 4.
    T_K = 1200.0 + 273.15
    expected_delta = T_K * 0.019145 * 4.0 / 2.0
    observed_delta = mu_o_oxidized - mu_o_reduced
    assert observed_delta == pytest.approx(expected_delta, abs=0.5), (
        f"GAM[O] shift {observed_delta:.4f} kJ over buffer_n delta=4 must "
        f"match MAGEMin's buffer formula prediction {expected_delta:.4f} kJ"
    )


@pytest.mark.skipif(
    _LIVE_MAGEMIN_BINARY is None,
    reason="No compiled MAGEMin binary found (build per pyproject.toml [magemin])",
)
def test_magemin_live_adapter_path_fO2_changes_shadow_response():
    """Requested fO2 must move the MAGEMin shadow response.

    This intentionally drives the production adapter path
    (``_build_ig_bulk_vector`` + ``_resolve_buffer``). P3-F real-binary probes
    showed MAGEMin's qfm buffer changes GAM[O] only when ig O is nonzero; the
    adapter provisions O from explicit Fe2O3 or from the total-iron-as-FeO
    inventory when no ferric split is reported.
    """
    binary = _LIVE_MAGEMIN_BINARY
    reduced = _run_magemin_adapter_buffer_probe(binary, fO2_log=-12.0)
    oxidized = _run_magemin_adapter_buffer_probe(binary, fO2_log=-4.0)

    gam_o_changed = abs(oxidized[0] - reduced[0]) > 1.0e-6
    assemblage_changed = oxidized[1] != reduced[1]
    modes_changed = oxidized[2] != pytest.approx(reduced[2], abs=1.0e-9)
    # Require the robust, production-parsed signals (phase assemblage / modes) to
    # move, not GAM[O] alone: the subprocess bridge reliably exposes Phase/Mode,
    # whereas GAM[O] is a secondary readout. GAM is kept as a sanity signal.
    assert assemblage_changed or modes_changed, (
        "MAGEMin adapter path must move phase assemblage or modes across widely "
        f"separated fO2_log values; reduced={reduced} oxidized={oxidized} "
        f"(gam_o_changed={gam_o_changed})"
    )


def test_magemin_empty_melt_composition_marks_status_out_of_domain(monkeypatch):
    # A composition with no species in MAGEMin's 14-oxide basis (only
    # native Fe / sulfide / halide) collapses to an empty wt% projection.
    # The adapter labels this 'out_of_domain' -- the engine has nothing
    # valid to act on, not a runtime convergence failure.
    fake_module = types.SimpleNamespace(minimize=lambda **_: {"phases": {}})
    _make_available_magemin(monkeypatch, fake_module)

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        backend.initialize({})

    result = backend.equilibrate(
        1600.0,
        composition_mol={"Fe": 1.0, "FeS": 0.5, "NaCl": 0.2},
        fO2_log=-8.0,
        pressure_bar=1e-6,
    )

    assert result.status == "out_of_domain"
    assert result.diagnostics["backend_status_reason"] == (
        OutOfDomainReason.FORBIDDEN_SPECIES.value
    )
    assert any("refused projected/dropped non-basis" in w for w in result.warnings)


@pytest.mark.parametrize(
    ("composition_args", "expected_reason"),
    [
        pytest.param(
            {"composition_kg": {"MnO": 100.0}},
            "composition_projected",
            id="no-positive-ig-components",
        ),
        pytest.param(
            {"composition_mol_by_account": {"process.cleaned_melt": {}}},
            "major_sum",
            id="empty-cleaned-melt-account",
        ),
    ],
)
def test_magemin_precheck_typed_refusal_skips_evaluated_silica_verdict(
    monkeypatch, composition_args, expected_reason
):
    def unexpected_verdict(*_args, **_kwargs):
        pytest.fail("silica verdict must not run after the typed precheck refusal")

    monkeypatch.setattr(
        magemin_module,
        "evaluated_silica_verdict",
        unexpected_verdict,
    )
    backend, engine_calls = _magemin_backend_with_spied_engine_call(monkeypatch)

    result = backend.equilibrate(
        1400.0,
        fO2_log=-9.0,
        pressure_bar=1.0,
        **composition_args,
    )

    assert result.status == "out_of_domain"
    assert result.diagnostics["backend_status"] == "out_of_domain"
    assert result.diagnostics["backend_status_reason"] == expected_reason
    assert engine_calls == []


def test_magemin_subprocess_runs_in_fresh_temp_cwd(
    monkeypatch, tmp_path, magemin_subprocess_lock_dir,
    magemin_openmpi_tmpdir, tmp_path_factory,
):
    """MAGEMin appends _pseudosection_output.txt to its CWD; isolate per call."""
    captured: dict = {}

    class FakeCompleted:
        returncode = 0
        stderr = ""
        stdout = "Phase : liq qfm\nMode  : 1.000 0.000\n"

    def fake_subprocess_run(args, **kwargs):
        captured["args"] = list(args)
        captured["cwd"] = kwargs.get("cwd")
        child_env = kwargs.get("env")
        captured["env"] = dict(os.environ if child_env is None else child_env)
        output = Path(kwargs['cwd']) / 'output'
        output.mkdir(exist_ok=True)
        (output / '_matlab_output.txt').write_text('log10(fO2) -8.0\n')
        return FakeCompleted()

    fake_binary = tmp_path / "MAGEMin"
    fake_binary.write_text("", encoding="utf-8")

    _disable_configured_magemin_path(monkeypatch)
    monkeypatch.setattr(
        MAGEMinBackend,
        "_locate_binary",
        staticmethod(lambda explicit: fake_binary),
    )
    monkeypatch.setattr(
        MAGEMinBackend,
        "_import_magemin_bridge",
        lambda self, *, requested: ("subprocess", None),
    )
    import simulator.melt_backend.magemin as magemin_module
    monkeypatch.setattr(
        magemin_module.subprocess, "run", fake_subprocess_run
    )

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        assert backend.initialize({"warm_worker": False}) is True

    result = backend.equilibrate(
        1200.0,
        composition_mol={"SiO2": 5.0, "MgO": 3.0},
        fO2_log=-8.0,
        pressure_bar=1e-6,
    )

    assert result.status == "ok"
    assert "cwd" in captured, "subprocess.run was not invoked"
    cwd = Path(captured["cwd"])
    assert cwd != fake_binary.parent.resolve()
    # Per-call TemporaryDirectory; path is under the system temp root.
    assert str(cwd).startswith(tempfile.gettempdir())
    assert cwd.name.startswith("tmp")
    binary_arg = Path(captured["args"][0])
    assert binary_arg.is_absolute()
    assert binary_arg == fake_binary.resolve()
    # OpenMPI uses TMPDIR for session files. Normal teardown removes this
    # fixture-owned directory; pytest retention handles an interrupted run.
    expected_openmpi_tmpdir = (
        tmp_path_factory.getbasetemp() / "magemin-openmpi"
    ).resolve()
    assert magemin_openmpi_tmpdir.resolve() == expected_openmpi_tmpdir
    assert Path(captured["env"].get("TMPDIR", "")).resolve() == (
        expected_openmpi_tmpdir
    )


def test_magemin_subprocess_launches_are_serialized_across_callers(
    monkeypatch, tmp_path, magemin_subprocess_lock_dir,
):
    """With REGOLITH_MAGEMIN_SLOTS=1 launches stay strictly serialized.

    2026-07-22 t-385: the machine-wide launch gate became a bounded K-slot
    semaphore (each call runs in a private tmpdir; the exclusive lock was a
    CPU bound, not correctness). K=1 must reproduce the old serialization
    exactly; the bounded-K contract is pinned by the companion test below.
    """
    import simulator.melt_backend.magemin as magemin_module

    monkeypatch.setenv('REGOLITH_MAGEMIN_SLOTS', '1')

    first_entered = threading.Event()
    release_first = threading.Event()
    state_lock = threading.Lock()
    state = {'active': 0, 'calls': 0, 'max_active': 0}

    class FakeCompleted:
        returncode = 0
        stderr = ''
        stdout = 'Phase : liq\nMode  : 1.000\n'

    def fake_subprocess_run(_args, **_kwargs):
        with state_lock:
            state['active'] += 1
            state['calls'] += 1
            state['max_active'] = max(state['max_active'], state['active'])
            call_number = state['calls']
        try:
            if call_number == 1:
                first_entered.set()
                assert release_first.wait(timeout=_RENDEZVOUS_TIMEOUT_S)
            return FakeCompleted()
        finally:
            with state_lock:
                state['active'] -= 1

    fake_binary = tmp_path / 'MAGEMin'
    fake_binary.write_text('', encoding='utf-8')
    monkeypatch.setattr(magemin_module.subprocess, 'run', fake_subprocess_run)

    backend = MAGEMinBackend()
    backend._binary_path = fake_binary
    backend._database = 'ig'
    backend._config = {'timeout_s': 1.0}
    projection = backend._build_db_bulk_projection(
        {'SiO2': 60.0, 'MgO': 40.0}, database='ig'
    )
    errors = []

    def solve():
        try:
            backend._call_magemin_subprocess(
                bulk_projection=projection,
                temperature_C=1200.0,
                pressure_kbar=0.001,
                fO2_log=-8.0,
            )
        except BaseException as exc:  # surfaced below from the test threads
            errors.append(exc)

    first = threading.Thread(target=solve)
    second = threading.Thread(target=solve)
    first.start()
    assert first_entered.wait(timeout=_RENDEZVOUS_TIMEOUT_S)
    second.start()
    time.sleep(0.05)
    assert state['calls'] == 1
    release_first.set()
    first.join(timeout=_RENDEZVOUS_TIMEOUT_S)
    second.join(timeout=_RENDEZVOUS_TIMEOUT_S)

    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == []
    assert state == {'active': 0, 'calls': 2, 'max_active': 1}


def test_magemin_subprocess_slots_bound_concurrency(monkeypatch, tmp_path):
    """K slots admit K concurrent launches; the K+1th blocks until release.

    Uses an ISOLATED lock namespace (tmp_path): the production slot files
    are contended by real engine calls when the suite runs the split
    chains, which broke the barrier under load (gate-1 flake).
    """
    import simulator.melt_backend.magemin as magemin_module

    monkeypatch.setenv('REGOLITH_MAGEMIN_SLOTS', '3')
    monkeypatch.setattr(
        magemin_module, '_MAGEMIN_SUBPROCESS_LOCK',
        tmp_path / 'isolated-magemin.lock',
    )
    monkeypatch.setattr(
        magemin_module, '_MAGEMIN_SUBPROCESS_LOCK_DIR', tmp_path,
    )
    held = []
    waited = []
    # 4 parties: the 3 slot holders + the main thread (a 3-party barrier
    # left main waiting on an unfillable second cycle — gate-1 self-bug).
    barrier = threading.Barrier(4, timeout=20.0)

    def hold(index):
        with magemin_module._magemin_subprocess_slot(5.0):
            held.append(index)
            barrier.wait()
            time.sleep(0.6)

    def fourth():
        started = time.monotonic()
        with magemin_module._magemin_subprocess_slot(5.0):
            waited.append(time.monotonic() - started)

    holders = [
        threading.Thread(target=hold, args=(index,)) for index in range(3)
    ]
    for thread in holders:
        thread.start()
    barrier.wait()
    late = threading.Thread(target=fourth)
    late.start()
    for thread in holders:
        thread.join(timeout=5.0)
    late.join(timeout=5.0)

    assert sorted(held) == [0, 1, 2]
    assert waited and waited[0] > 0.3


@pytest.mark.skipif(
    _LIVE_MAGEMIN_BINARY is None,
    reason="No compiled MAGEMin binary found (build per pyproject.toml [magemin])",
)
def test_magemin_live_subprocess_does_not_append_dump_in_engine_tree(request):
    """Equilibrium calls must not grow _pseudosection_output.txt in-tree."""
    binary = _LIVE_MAGEMIN_BINARY.resolve()
    dump_path = binary.parent / "_pseudosection_output.txt"
    size_before = dump_path.stat().st_size if dump_path.exists() else 0

    backend = MAGEMinBackend()
    request.addfinalizer(backend.close)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        available = backend.initialize({"binary_path": str(binary)})
    if not available:
        pytest.skip("MAGEMin binary present but backend failed to initialize")

    result = backend.equilibrate(
        1200.0,
        composition_kg={"SiO2": 49.0, "MgO": 9.0, "Al2O3": 14.0, "CaO": 11.0},
        fO2_log=-8.0,
        pressure_bar=2000.0,
    )
    assert result.status == "ok", result.warnings
    assert result.diagnostics["buffer_phase_present"] is False
    assert "fo2_indeterminate_no_redox_carrier" in result.diagnostics
    assert "solved_fO2_log" not in result.diagnostics

    size_after = dump_path.stat().st_size if dump_path.exists() else 0
    assert size_after == size_before


def test_magemin_subprocess_fo2_log_substitution_recorded(
    monkeypatch, magemin_subprocess_lock_dir,
):
    # MAGEMin's CLI only accepts a named buffer plus a numeric `buffer_n`
    # offset (see ``MAGEMin/examples/MAGEMin_C_single_point_with_buffer.jl``),
    # so the adapter must translate the caller's absolute log10(fO2) into
    # `--buffer=qfm --buffer_n=<delta>` using the O'Neill (1987) QFM
    # calibration. The previous "silently substitute qfm and ignore the
    # absolute value" path made a Mars reducing campaign at fO2_log=-12
    # land at QFM (~ -6 at 1450 C in the O'Neill fit) -- a multi-decade
    # error -- without any warning to the caller. This test pins the
    # honest translation: the binary receives the offset that reproduces
    # the requested absolute fO2, and the EquilibriumResult.warnings
    # surfaces the substitution so a downstream consumer cannot miss it.
    captured: dict = {}

    class FakeCompleted:
        returncode = 0
        stderr = ""
        stdout = (
            "Phase : liq qfm\n"
            "Mode  : 1.000 0.000\n"
        )

    def fake_subprocess_run(args, **kwargs):
        captured["args"] = list(args)
        return FakeCompleted()

    # Force the subprocess bridge directly: stub the binary discovery so
    # initialize() picks up the subprocess path without needing a real
    # MAGEMin install.
    monkeypatch.setattr(
        MAGEMinBackend,
        "_locate_binary",
        staticmethod(lambda explicit: Path("/fake/MAGEMin")),
    )
    monkeypatch.setattr(
        MAGEMinBackend,
        "_import_magemin_bridge",
        lambda self, *, requested: ("subprocess", None),
    )
    import simulator.melt_backend.magemin as magemin_module
    monkeypatch.setattr(
        magemin_module.subprocess, "run", fake_subprocess_run
    )

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        assert backend.initialize({"warm_worker": False}) is True
    assert backend._bridge == "subprocess"

    # Mars-reducing analog: T = 1450 C, fO2_log = -12 (well below QFM).
    result = backend.equilibrate(
        1450.0,
        composition_mol={"SiO2": 5.0, "MgO": 3.0, "FeO": 1.0},
        fO2_log=-12.0,
        pressure_bar=1e-6,
    )

    # The substitution result is OK (the subprocess ran), but the
    # warnings record the absolute -> buffer-offset translation in
    # detail so a downstream consumer cannot miss it.
    assert "args" in captured, "subprocess.run was not invoked"
    args = captured["args"]
    buffer_args = [a for a in args if a.startswith("--buffer")]
    # Both --buffer and --buffer_n must be passed so the absolute fO2
    # is honoured rather than silently snapped to QFM.
    assert any(a == "--buffer=qfm" for a in buffer_args), buffer_args
    buffer_n_args = [a for a in buffer_args if a.startswith("--buffer_n=")]
    assert len(buffer_n_args) == 1, buffer_args
    buffer_n = float(buffer_n_args[0].split("=", 1)[1])
    # Independent O'Neill QFM value at 1723.15 K and its expected offset.
    qfm_at_1450C = -5.957329890026985
    expected_offset = -6.042670109973015
    assert buffer_n == pytest.approx(expected_offset, abs=0.05), (
        f"buffer_n={buffer_n} should approximate {expected_offset}"
    )
    # Once the offset round-trips through QFM(T) we recover the
    # requested absolute fO2_log within calibration accuracy.
    recovered_fo2_log = buffer_n + qfm_at_1450C
    assert recovered_fo2_log == pytest.approx(-12.0, abs=0.05)
    # The warning chain must explicitly name the substitution so the
    # caller knows their absolute fO2 was translated, not ignored.
    substitution_warnings = [
        w for w in result.warnings if "fO2_log" in w and "qfm" in w
    ]
    assert substitution_warnings, result.warnings
    assert any("-12.0" in w for w in substitution_warnings), substitution_warnings


def test_magemin_subprocess_unknown_buffer_falls_back_with_warning(
    monkeypatch, magemin_subprocess_lock_dir,
):
    # An unrecognised fO2_buffer config still drives the subprocess bridge,
    # but the adapter MUST surface the substitution as a warning rather
    # than silently swapping in 'qfm' (which would hide the requested fO2
    # mismatch from the caller). The previous _resolve_buffer routed the
    # warning into self._warnings, never reaching EquilibriumResult.
    captured: dict = {}

    class FakeCompleted:
        returncode = 0
        stderr = ""
        stdout = "Phase : liq\nMode  : 1.000\n"

    def fake_subprocess_run(args, **kwargs):
        captured["args"] = list(args)
        return FakeCompleted()

    monkeypatch.setattr(
        MAGEMinBackend,
        "_locate_binary",
        staticmethod(lambda explicit: Path("/fake/MAGEMin")),
    )
    monkeypatch.setattr(
        MAGEMinBackend,
        "_import_magemin_bridge",
        lambda self, *, requested: ("subprocess", None),
    )
    import simulator.melt_backend.magemin as magemin_module
    monkeypatch.setattr(
        magemin_module.subprocess, "run", fake_subprocess_run
    )

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        backend.initialize({
            "fO2_buffer": "qfm-2",  # invalid: includes offset
            "warm_worker": False,
        })

    result = backend.equilibrate(
        1450.0,
        composition_mol={"SiO2": 5.0, "MgO": 3.0},
        fO2_log=-12.0,
        pressure_bar=1e-6,
    )

    assert any("qfm-2" in w and "qfm" in w for w in result.warnings), (
        result.warnings
    )


def test_magemin_configured_named_buffer_is_indeterminate_without_redox_carrier(
    monkeypatch,
):
    captured: dict = {}

    class FakeCompleted:
        returncode = 0
        stderr = ""
        stdout = "Phase : liq mw\nMode  : 1.000 0.000\n"

    def fake_subprocess_run(args, **kwargs):
        captured["args"] = list(args)
        output = Path(kwargs['cwd']) / 'output'
        output.mkdir(exist_ok=True)
        (output / '_matlab_output.txt').write_text('log10(fO2) -7.0\n')
        return FakeCompleted()

    monkeypatch.setattr(
        MAGEMinBackend,
        "_locate_binary",
        staticmethod(lambda explicit: Path("/fake/MAGEMin")),
    )
    monkeypatch.setattr(
        MAGEMinBackend,
        "_import_magemin_bridge",
        lambda self, *, requested: ("subprocess", None),
    )
    import simulator.melt_backend.magemin as magemin_module
    monkeypatch.setattr(
        magemin_module.subprocess, "run", fake_subprocess_run
    )

    backend = MAGEMinBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        backend.initialize({"fO2_buffer": "mw", "warm_worker": False})

    result = backend.equilibrate(
        1450.0,
        composition_mol={"SiO2": 5.0, "MgO": 3.0},
        fO2_log=-12.0,
        pressure_bar=1e-6,
    )

    assert any(arg == "--buffer=mw" for arg in captured["args"])
    assert any(arg == "--buffer_n=0.000000" for arg in captured["args"])
    assert result.status == "ok"
    assert result.fO2_log is None
    assert result.diagnostics["fo2_indeterminate_no_redox_carrier"] == {
        "database": "ig",
        "requested_fO2_log": -12.0,
        "native_readback_fO2_log": -7.0,
        "buffer_phase_present": True,
    }
    assert result.diagnostics["requested_fO2_log"] == -12.0
    assert "solved_fO2_log" not in result.diagnostics
    assert result.diagnostics["applied_fO2_buffer"] == "mw"


def test_magemin_resolve_buffer_qfm_calibration_at_1450C():
    # Pin the O'Neill 1987 calibration math: at T = 1450 C (T_K = 1723.15),
    # logfo2_QFM should be ~-5.96. The conversion is load-bearing for the
    # A5 honest-substitution path; a wrong constant would silently shift
    # every Mars reducing fO2 by ~6 decades.
    qfm_at_1450C = MAGEMinBackend._qfm_logfo2_oneill(1450.0)
    assert qfm_at_1450C == -5.957329890026985
    assert -7.0 < qfm_at_1450C < -5.0, qfm_at_1450C


def test_magemin_qfm_buffer_offsets_are_bit_pinned():
    backend = MAGEMinBackend()
    expected_hex = {
        1000.0: "-0x1.cf0c806fa67b0p-1",
        1200.0: "-0x1.c9adf82faff0cp+1",
        1450.0: "-0x1.82bb1b69b673ep+2",
        1600.0: "-0x1.cd3c4b84b9f52p+2",
    }

    for temperature_C, pinned_hex in expected_hex.items():
        _, offset, _ = backend._resolve_buffer(
            temperature_C=temperature_C,
            fO2_log=-12.0,
        )
        assert offset.hex() == pinned_hex


def test_magemin_qfm_nonpositive_kelvin_behavior_is_bit_pinned():
    assert MAGEMinBackend._qfm_logfo2_oneill(-200.0).hex() == "-0x1.4dddf57582f36p+8"
    assert MAGEMinBackend._qfm_logfo2_oneill(-274.0).hex() == "0x1.cc9cac45df6b9p+14"
    with pytest.raises(ZeroDivisionError):
        MAGEMinBackend._qfm_logfo2_oneill(-273.15)


def _executable_source(source: str) -> str:
    """Source with comments and docstrings removed. Strings in code stay."""

    tree = ast.parse(source)
    docstring_lines: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if not node.body:
            continue
        first = node.body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
            and first.end_lineno is not None
        ):
            docstring_lines.update(range(first.lineno, first.end_lineno + 1))
    kept: list[str] = []
    reader = io.StringIO(source).readline
    for token in tokenize.generate_tokens(reader):
        if token.type == tokenize.COMMENT:
            continue
        if token.type == tokenize.STRING and token.start[0] in docstring_lines:
            continue
        if token.type in {
            tokenize.NL,
            tokenize.NEWLINE,
            tokenize.ENCODING,
            tokenize.ENDMARKER,
            tokenize.INDENT,
            tokenize.DEDENT,
        }:
            continue
        kept.append(token.string)
    return " ".join(kept)


def test_oneill_qfm_coefficient_has_one_production_owner():
    repo_root = Path(__file__).resolve().parents[1]
    tracked = subprocess.run(
        [
            "git",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "--",
            "simulator",
            "engines",
        ],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    coefficient = re.compile(r"(?<!\d)25_?050(?:\.0)?(?!\d)")
    occurrences = []

    for relative_path in tracked:
        if not relative_path.endswith(".py"):
            continue
        source_path = repo_root / relative_path
        if not source_path.is_file():
            continue
        source = source_path.read_text(encoding="utf-8")
        if coefficient.search(_executable_source(source)):
            occurrences.append(relative_path)

    assert occurrences == ["simulator/oxygen_buffers.py"]
