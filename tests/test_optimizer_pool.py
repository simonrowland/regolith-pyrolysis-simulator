from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import replace
import fcntl
import json
import os
import pickle
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from types import MappingProxyType

import pytest

from simulator.backend_names import (
    ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
    ProprietaryEngineRefusal,
)
from simulator.chemistry.kernel import ProposalRejected
from simulator.core import PoisonedHourError, PoisonedHourState
import simulator.engine_pool as engine_pool_module
from simulator.engine_pool import EngineWorkerRemoteError
import simulator.optimize.evaluate as evaluate_module
import simulator.optimize.pool as pool_module
from tests._plugins.time_isolation import patch_module_time
from simulator.optimize.determinism import THREAD_ENV_VARS, deterministic_result_view, pin_worker_env
from simulator.optimize.evalspec import EvalSpec, cache_key, canonical_evalspec_json
from simulator.optimize.evaluate import (
    BackendUnavailableAbort,
    EngineBugAbort,
    FailureCategory,
    RunReference,
    ScoredResult,
)
from simulator.optimize.objective import ObjectiveValue, ObjectiveVector
from simulator.optimize.physics import GateMargin, ThresholdSpec
from simulator.optimize.pool import (
    PoolEvaluationRequest,
    evaluate_batch,
    resolve_eval_timeout_seconds,
)
from simulator.optimize.profiles import load_profile
from simulator.optimize.recipe import RecipePatch
from simulator.optimize.results_store import ResultStore
from simulator.supervised_process_pool import (
    _exclude_task_waits,
    supervised_process_map,
)

# Pool tests encode a synthetic integer signal on a real allowlist-v12 knob so
# RecipePatch.recipe_id / resolve_conditional_patch validate (post-t-155).
# Signal range used by this file is roughly [-1, 99]; base 1300 keeps every
# encoded value inside furnace_max_T_C bounds [1200, 2000].
_POOL_TEST_KNOB = "furnace_max_T_C"
_POOL_TEST_SIGNAL_BASE = 1300.0

# Hang bound for reaping a SIGKILL'd fixture process in test cleanup. Not a
# latency claim about the pool under test.
_RENDEZVOUS_TIMEOUT_S = 30.0


_DATA_DIGESTS = {
    "setpoints": "setpoints-digest",
    "feedstocks": "feedstocks-digest",
    "foulant_thermo": "foulant-thermo-digest",
    "materials": "materials-digest",
    "vapor_pressures": "vapor-digest",
    "species_catalog": "species-catalog-digest",
    "profile": "profile-digest",
}


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_eval_timeout_rejects_nonfinite_values(value: str) -> None:
    with pytest.raises(ValueError, match="finite and positive"):
        resolve_eval_timeout_seconds(value)


@pytest.mark.parametrize("value", [True, False])
def test_eval_timeout_rejects_bool_before_numeric_conversion(value: bool) -> None:
    with pytest.raises(ValueError, match="must not be bool"):
        resolve_eval_timeout_seconds(value)


@pytest.mark.parametrize("value", [1, 1.0, "1.0"])
def test_eval_timeout_accepts_positive_numeric_values(value: int | float | str) -> None:
    assert resolve_eval_timeout_seconds(value) == 1.0


def test_supervised_pool_retries_broken_pool_inflight_tasks_before_failing_one() -> None:
    tasks = ("healthy", "crashing")
    executors: list[object] = []
    submitted: list[tuple[int, str]] = []

    class FakeExecutor:
        def __init__(self, generation: int) -> None:
            self.generation = generation

        def submit(self, _worker, task, *_args):
            submitted.append((self.generation, task))
            future = Future()
            future.generation = self.generation
            future.task = task
            if self.generation:
                if task == "crashing":
                    future.set_exception(BrokenProcessPool("task worker exited"))
                else:
                    future.set_result(f"ok:{task}")
            return future

        def shutdown(self, *, wait, cancel_futures):
            del wait, cancel_futures

    def make_executor(_workers, _initializer, _context):
        executor = FakeExecutor(len(executors))
        executors.append(executor)
        return executor

    def wait_fn(futures, *, timeout, return_when):
        del timeout, return_when
        ordered = sorted(futures, key=lambda future: future.task != "healthy")
        if ordered and ordered[0].generation == 0:
            for future in ordered:
                future.set_exception(BrokenProcessPool("one worker exited"))
        return ordered, ()

    results = supervised_process_map(
        tasks,
        lambda task: f"ok:{task}",
        max_workers=2,
        wait_fn=wait_fn,
        executor_factory=make_executor,
        abort_executor=lambda *_args: True,
        handle_worker_error=lambda task, _error: f"failed:{task}",
    )

    assert results == ("ok:healthy", "failed:crashing")
    assert submitted == [
        (0, "healthy"),
        (0, "crashing"),
        (1, "healthy"),
        (1, "crashing"),
    ]


def test_eval_timeout_rejects_numpy_bool_scalars() -> None:
    np = pytest.importorskip("numpy")
    for value in (np.True_, np.False_):
        with pytest.raises(ValueError, match="must be int, float, or str"):
            resolve_eval_timeout_seconds(value)


def test_eval_timeout_does_not_charge_queue_wait_before_execution_start() -> None:
    """RC-32: timeout bounds execution, not submit-to-start queue latency.

    A future that has been submitted but has not written a start marker must
    not expire at the eval timeout. Once execution starts, the same elapsed
    window does expire. A never-started occupying slot still expires at the
    startup bound so the clock cannot run forever.
    """
    future: Future[object] = Future()
    now = time.monotonic()
    dummy_task = object()
    queued = pool_module._expired_futures(
        {future: dummy_task},  # type: ignore[dict-item]
        submitted_at={future: now - 5.0},
        started_at={},
        timeout_seconds=1.0,
    )
    assert queued == ()

    running = pool_module._expired_futures(
        {future: dummy_task},  # type: ignore[dict-item]
        submitted_at={future: now - 5.0},
        started_at={future: now - 1.0},
        timeout_seconds=1.0,
    )
    assert running == (future,)

    startup = pool_module._startup_timeout_seconds(1.0)
    assert startup == 30.0
    never_started = pool_module._expired_futures(
        {future: dummy_task},  # type: ignore[dict-item]
        submitted_at={future: now - startup},
        started_at={},
        timeout_seconds=1.0,
    )
    assert never_started == (future,)


def _mark_fake_eval_started(task: object) -> None:
    output_dir = Path(getattr(task, "output_dir"))
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / pool_module._EVAL_STARTED_MARKER).write_text(
        f"{os.getpid()}\n", encoding="utf-8"
    )


@pytest.fixture(autouse=True)
def _restore_thread_env() -> object:
    snapshot = {name: os.environ.get(name) for name in THREAD_ENV_VARS}
    yield
    for name, value in snapshot.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def test_read_pid_log_drops_recycled_and_dead_pids(tmp_path: Path) -> None:
    """Grind-infra sweep Finding 5: a tracked child PID that exited and had its
    number recycled by the OS must NOT be returned for SIGKILL — otherwise the
    timeout reaper can kill an unrelated process on a shared studio. The PID log
    records each child's start time; _read_pid_log verifies it against the live
    process and drops recycled/dead entries."""
    proc = subprocess.Popen(["sleep", "30"])
    try:
        create_time = engine_pool_module._process_create_time(proc.pid)
        if create_time is None:
            pytest.skip("psutil create_time unavailable; identity guard inactive")
        # writer records "pid<TAB>start_time"
        written = tmp_path / ".child-pids-written"
        pool_module._append_child_pid(str(written), proc.pid)
        line = written.read_text(encoding="utf-8").strip()
        assert "\t" in line and line.split("\t")[0] == str(proc.pid)

        dead_pid = 999_999
        mixed = tmp_path / ".child-pids"
        mixed.write_text(
            f"{proc.pid}\t{create_time:.6f}\n"   # genuine live child -> keep
            f"{dead_pid}\t{create_time:.6f}\n",  # dead pid -> drop
            encoding="utf-8",
        )
        got = pool_module._read_pid_log(mixed)
        assert proc.pid in got
        assert dead_pid not in got

        # Recorded start time no longer matching the live PID (recycled) -> drop.
        recycled = tmp_path / ".child-pids-recycled"
        recycled.write_text(
            f"{proc.pid}\t{create_time + 500.0:.6f}\n", encoding="utf-8"
        )
        assert pool_module._read_pid_log(recycled) == ()

        # Legacy bare-PID lines still resolve (unverified backward-compat path).
        legacy = tmp_path / ".child-pids-legacy"
        legacy.write_text(f"{proc.pid}\n", encoding="utf-8")
        assert proc.pid in pool_module._read_pid_log(legacy)
    finally:
        proc.kill()
        proc.wait()


def test_tracked_popen_remains_subscriptable_and_logs_child_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runtime ``subprocess.Popen[bytes]`` must succeed while pid tracking is installed.

    Studio IPython 9.14 evaluates that subscript at import (no
    ``from __future__ import annotations``). The optimizer worker installs
    tracking before an analytical hour reaches alphamelts initialize, which
    imports VapoRock, which imports IPython. A function stand-in raises
    ``TypeError: 'function' object is not subscriptable`` and the pool reports
    ``BackendUnavailableAbort``. Laptop IPython 9.17 defers the annotation, so
    the study file stays green there without this forced subscript.
    """
    original = subprocess.Popen
    log_path = tmp_path / "children.pid"
    monkeypatch.setenv(pool_module._CHILD_PID_LOG_ENV, str(log_path))
    restore = pool_module._install_child_pid_tracking()
    proc: subprocess.Popen[str] | None = None
    try:
        assert subprocess.Popen[bytes] == original[bytes]
        proc = subprocess.Popen(
            [sys.executable, "-c", "pass"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # The installed name is the tracker. Callers use
        # isinstance(proc, subprocess.Popen) against that name.
        assert isinstance(proc, subprocess.Popen)
        assert isinstance(proc, original)
        recorded = log_path.read_text(encoding="utf-8").splitlines()[0].split("\t", 1)[0]
        assert recorded == str(proc.pid)
    finally:
        restore()
        if proc is not None:
            proc.wait(timeout=10)
    assert subprocess.Popen is original


def _process_pool_unavailable_reason() -> str | None:
    executor: ProcessPoolExecutor | None = None
    try:
        executor = ProcessPoolExecutor(max_workers=1)
        # Probe with os.getpid, not a test-module function: spawn reimports
        # the callable's module, and importing this file under co-tenancy
        # (loadavg 50-100 / 18 CPU) exceeded the 5s probe and skipped the
        # timeout/abort regressions. os.getpid is stdlib-picklable.
        future = executor.submit(os.getpid)
        future.result(timeout=5)
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    finally:
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
    return None


@pytest.fixture(scope="module")
def spawnable_process_pool() -> None:
    reason = _process_pool_unavailable_reason()
    if reason is not None:
        pytest.skip(f"requires a spawnable process pool: {reason}")


def _patch(value: int) -> RecipePatch:
    """Build a schema-valid patch carrying a pool-test integer signal."""
    return RecipePatch.from_nested(
        {_POOL_TEST_KNOB: _POOL_TEST_SIGNAL_BASE + float(value)}
    )


def _patch_signal(patch: RecipePatch) -> int:
    """Decode the integer signal stored on the allowlist-v12 test knob."""
    return int(round(float(patch.to_nested()[_POOL_TEST_KNOB]) - _POOL_TEST_SIGNAL_BASE))


def _profile() -> dict[str, object]:
    return {
        "id": "pool-test-profile",
        "run": {
            "campaign": "C0",
            "hours": 2,
            "mass_kg": 10.0,
            "backend_name": "internal-analytical",
            "track": "pyrolysis",
        },
    }


def test_backend_name_for_fidelity_folds_request_alias_to_profile_overlay() -> None:
    profile = {
        "run": {"backend_name": "proprietary_remote"},
        "fidelities": {
            "internal-analytical": {"backend_name": "internal-analytical"}
        },
    }

    assert pool_module._backend_name_for_fidelity(
        profile, "stub", mode="optimizer_search"
    ) == "internal-analytical"


def test_backend_name_for_fidelity_folds_profile_alias_to_request() -> None:
    profile = {
        "run": {"backend_name": "proprietary_remote"},
        "fidelities": {"stub": {"backend_name": "internal-analytical"}},
    }

    assert (
        pool_module._backend_name_for_fidelity(
            profile, "internal-analytical", mode="optimizer_search"
        )
        == "internal-analytical"
    )


def test_unoverlaid_proprietary_backend_still_refuses() -> None:
    profile = {
        "run": {"backend_name": "proprietary_remote"},
        "fidelities": {"high": {"backend_name": "internal-analytical"}},
    }

    with pytest.raises(ProprietaryEngineRefusal):
        pool_module._backend_name_for_fidelity(
            profile, "stub", mode="optimizer_search"
        )


def _pool_task(
    index: int,
    *,
    feedstock_id: str,
    stage0_subprocess_required: bool,
    backend_name: str = "internal-analytical",
) -> pool_module._PoolTask:
    profile = _profile()
    profile["run"] = dict(profile["run"])
    profile["run"]["backend_name"] = backend_name
    return pool_module._PoolTask(
        index=index,
        patch=_patch(index + 1),
        feedstock_id=feedstock_id,
        fidelity="fast",
        profile=profile,
        candidate_id=None,
        output_dir=f"eval-{index:06d}",
        stage0_subprocess_required=stage0_subprocess_required,
    )


def test_supervised_deadline_passes_task_not_index_pair_to_wait_accounting(
    tmp_path: Path,
) -> None:
    task = replace(
        _pool_task(
            0,
            feedstock_id="lunar_mare_low_ti",
            stage0_subprocess_required=False,
        ),
        output_dir=str(tmp_path / "deadline-task"),
    )

    class PendingExecutor:
        def submit(self, _worker, _task, *_args):
            return Future()

        def shutdown(self, *, wait, cancel_futures):
            del wait, cancel_futures

    def wait_once(futures, *, timeout, return_when):
        del return_when
        time.sleep(max(0.002, float(timeout or 0.0)))
        return (), futures

    timed_out = []

    def handle_timeout(received_task, elapsed):
        timed_out.append((received_task, elapsed))
        return received_task.output_dir

    with _exclude_task_waits(pool_module._engine_elapsed_for_task):
        results = supervised_process_map(
            (task,),
            lambda _task: pytest.fail("pending task unexpectedly ran"),
            max_workers=1,
            timeout_seconds=0.001,
            wait_fn=wait_once,
            executor_factory=lambda *_args: PendingExecutor(),
            abort_executor=lambda *_args: True,
            handle_timeout=handle_timeout,
        )

    assert results == (task.output_dir,)
    assert len(timed_out) == 1
    received_task, elapsed = timed_out[0]
    assert received_task is task
    assert elapsed.charged_seconds >= 0.001


def test_warm_runtime_spec_requires_one_backend_and_one_feedstock() -> None:
    assert pool_module._warm_runtime_spec(
        (
            _pool_task(
                0,
                feedstock_id="lunar_mare_low_ti",
                stage0_subprocess_required=True,
            ),
            _pool_task(
                1,
                feedstock_id="mars_basalt",
                stage0_subprocess_required=True,
            ),
        )
    ) is None
    assert pool_module._warm_runtime_spec(
        (
            _pool_task(
                0,
                feedstock_id="lunar_mare_low_ti",
                stage0_subprocess_required=True,
                backend_name="internal-analytical",
            ),
            _pool_task(
                1,
                feedstock_id="lunar_mare_low_ti",
                stage0_subprocess_required=True,
                backend_name="alphamelts",
            ),
        )
    ) is None

    spec = pool_module._warm_runtime_spec(
        (
            _pool_task(
                0,
                feedstock_id="lunar_mare_low_ti",
                stage0_subprocess_required=True,
            ),
            _pool_task(
                1,
                feedstock_id="lunar_mare_low_ti",
                stage0_subprocess_required=True,
            ),
        )
    )

    assert spec == pool_module._WarmRuntimeSpec(
        backend_name=ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        feedstock_id="lunar_mare_low_ti",
        stage0_subprocess_required=True,
    )

    # Alias equivalence: legacy "internal-analytical" and the canonical token are one backend
    # identity, so a mixed alias pair must still warm (not fall back to None).
    alias_spec = pool_module._warm_runtime_spec(
        (
            _pool_task(
                0,
                feedstock_id="lunar_mare_low_ti",
                stage0_subprocess_required=True,
                backend_name="internal-analytical",
            ),
            _pool_task(
                1,
                feedstock_id="lunar_mare_low_ti",
                stage0_subprocess_required=True,
                backend_name="internal-analytical",
            ),
        )
    )
    assert alias_spec == pool_module._WarmRuntimeSpec(
        backend_name=ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        feedstock_id="lunar_mare_low_ti",
        stage0_subprocess_required=True,
    )


def _fake_evaluate(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
    output_dir: str,
    **_: object,
) -> ScoredResult:
    value = _patch_signal(patch)
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "artifact.txt").write_text(f"{candidate_id}:{value}\n")
    spec = _spec(patch, feedstock_id, fidelity, profile)
    return ScoredResult(
        candidate_id=candidate_id,
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=ObjectiveVector(
            (
                ObjectiveValue("oxygen_kg", "maximize", float(value), "kg", 0),
                ObjectiveValue("energy_kWh", "minimize", float(value + 10), "kWh", 1),
            )
        ),
        feasibility_margins={"pool_gate": _margin(value)},
        run_reference=RunReference(
            status="ok",
            trace={
                "value": value,
                "cwd": os.getcwd(),
                "output_dir": str(out),
                "thread_env": {name: os.environ.get(name) for name in THREAD_ENV_VARS},
                "backend_status": "ok",
                "backend_authoritative": True,
                "backend_name": "alphamelts",
                "engine_version": "petthermotools 1.2.3",
                "diagnostics": {
                    "backend_name": "alphamelts",
                    "engine_version": "petthermotools 1.2.3",
                },
                "snapshots": [{"mass_balance_error_pct": 0.0}],
            },
            product_summary={
                "oxygen_kg": float(value),
                "mass_closure": {
                    "status": "closed",
                    "mass_balance_error_pct": 0.0,
                },
                "wall_deposit_kg": {},
            },
            backend_name="alphamelts",
            backend_status="ok",
            backend_authoritative=True,
            evidence_class="melts",
        ),
        notes=("fake",),
    )


def _poison_one_pool_candidate(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
    output_dir: str,
    **kwargs: object,
) -> ScoredResult:
    if candidate_id == "poisoned":
        raise PoisonedHourError(
            PoisonedHourState(
                hour=160,
                committed_transition_count=3,
                aborting_exception_summary=(
                    "ProposalRejected: partial withdrawal from mixed-origin "
                    "process.overhead_gas.Na requires an explicitly amalgamated pool"
                ),
                aborting_exception_type=ProposalRejected,
            )
        )
    return _fake_evaluate(
        patch,
        feedstock_id,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
        output_dir=output_dir,
        **kwargs,
    )


def _store_rejected_evaluate(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
    output_dir: str,
    **kwargs: object,
) -> ScoredResult:
    result = _fake_evaluate(
        patch,
        feedstock_id,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
        output_dir=output_dir,
        **kwargs,
    )
    value = _patch_signal(patch)
    if value != 13:
        return result
    assert result.run_reference is not None
    rejected_reference = RunReference(
        status="ok",
        trace={
            "backend_status": "out_of_domain",
            "backend_authoritative": True,
            "backend_status_reason": "earned_terminal_rump_out_of_domain",
            "snapshots": [{"mass_balance_error_pct": 0.0}],
        },
        product_summary=result.run_reference.product_summary,
        backend_name="alphamelts",
        backend_status="out_of_domain",
        backend_authoritative=True,
        evidence_class="melts",
        backend_status_reason="earned_terminal_rump_out_of_domain",
    )
    return replace(
        result,
        run_reference=rejected_reference,
        notes=("backend_status=out_of_domain",),
    )


def _thermal_refusal_then_fake_evaluate(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
    output_dir: str,
    **kwargs: object,
) -> ScoredResult:
    if candidate_id in {"over-limit", "lab-over-limit", "over-max-hold"}:
        return evaluate_module.evaluate(
            patch,
            feedstock_id,
            fidelity,
            profile=profile,
            candidate_id=candidate_id,
            constraints=kwargs.get("constraints"),
            schema=kwargs.get("schema"),
        )
    return _fake_evaluate(
        patch,
        feedstock_id,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
        output_dir=output_dir,
        **kwargs,
    )


def _engine_bug_evaluate(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
    **_: object,
) -> ScoredResult:
    raise EngineBugAbort("worker engine bug", patch=patch, candidate_id=candidate_id)


def _sleepy_evaluate(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
    output_dir: str,
    **kwargs: object,
) -> ScoredResult:
    value = _patch_signal(patch)
    if value == 1:
        time.sleep(0.25)
    return _fake_evaluate(
        patch,
        feedstock_id,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
        output_dir=output_dir,
        **kwargs,
    )


def _slow_or_abort_evaluate(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
    output_dir: str,
    **kwargs: object,
) -> ScoredResult:
    value = _patch_signal(patch)
    if value == 50:
        time.sleep(20.0)
    if value == 99:
        raise EngineBugAbort(
            f"abort for candidate {candidate_id}",
            patch=patch,
            candidate_id=candidate_id,
        )
    if value < 0:
        spec = _spec(patch, feedstock_id, fidelity, profile)
        return ScoredResult(
            candidate_id=candidate_id,
            eval_spec=spec,
            cache_key=cache_key(spec),
            feasible=False,
            failure_category=FailureCategory.INFEASIBLE_RECIPE,
            feasibility_margins={"pool_gate": _margin(value)},
            failing_gates=("pool_gate",),
            run_reference=RunReference(status="ok", trace={"value": value}),
        )
    return _fake_evaluate(
        patch,
        feedstock_id,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
        output_dir=output_dir,
        **kwargs,
    )


def _magemin_slot_wait_evaluate(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
    output_dir: str,
    **kwargs: object,
) -> ScoredResult:
    from simulator.melt_backend.magemin import _magemin_subprocess_slot

    with _magemin_subprocess_slot():
        return _fake_evaluate(
            patch,
            feedstock_id,
            fidelity,
            profile=profile,
            candidate_id=candidate_id,
            output_dir=output_dir,
            **kwargs,
        )


def _optimizer_result_after_magemin_slot_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> ScoredResult:
    import simulator.melt_backend.magemin as magemin_module

    lock_dir = tmp_path / 'magemin-locks'
    lock_dir.mkdir()
    lock_path = lock_dir / 'magemin-subprocess.lock'
    monkeypatch.setattr(magemin_module, '_MAGEMIN_SUBPROCESS_LOCK_DIR', lock_dir)
    monkeypatch.setattr(magemin_module, '_MAGEMIN_SUBPROCESS_LOCK', lock_path)
    monkeypatch.setenv('REGOLITH_MAGEMIN_MAX_CONCURRENCY', '2')
    wait_started = threading.Event()
    lock_files = []
    real_flock = fcntl.flock

    for slot_path in (lock_path, lock_path.with_suffix('.slot1')):
        handle = slot_path.open('a+b')
        real_flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock_files.append(handle)

    def release_slots() -> None:
        while lock_files:
            handle = lock_files.pop()
            try:
                real_flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    def observe_contention(fd: int, operation: int) -> None:
        try:
            real_flock(fd, operation)
        except BlockingIOError:
            wait_started.set()
            raise

    monkeypatch.setattr(magemin_module.fcntl, 'flock', observe_contention)
    task = replace(
        _pool_task(
            0,
            feedstock_id='lunar_mare_low_ti',
            stage0_subprocess_required=False,
        ),
        candidate_id='magemin-slot-wait',
        output_dir=str(tmp_path / 'magemin-slot-wait'),
    )

    class ThreadExecutor:
        def __init__(self) -> None:
            self.threads: list[threading.Thread] = []

        def submit(self, worker, submitted_task, *worker_args):
            future: Future[object] = Future()

            def run() -> None:
                try:
                    future.set_result(worker(submitted_task, *worker_args))
                except BaseException as exc:
                    future.set_exception(exc)

            thread = threading.Thread(target=run, daemon=True)
            self.threads.append(thread)
            thread.start()
            return future

        def shutdown(self, *, wait: bool, cancel_futures: bool) -> None:
            del wait, cancel_futures
            release_slots()
            for thread in self.threads:
                thread.join(timeout=5.0)

    wait_count = 0

    def pool_wait(futures, *, timeout, return_when):
        nonlocal wait_count
        del timeout, return_when
        wait_count += 1
        if wait_count == 1:
            assert wait_started.wait(timeout=5.0)
            time.sleep(0.15)
            return set(), set(futures)
        release_slots()
        done = {future for future in futures if future.result(timeout=5.0) is not None}
        return done, set(futures) - done

    monkeypatch.setattr(pool_module, '_create_executor', lambda *_args: ThreadExecutor())
    monkeypatch.setattr(pool_module, 'wait', pool_wait)
    monkeypatch.setattr(pool_module, '_optimizer_task_has_started', lambda _task: True)
    try:
        return pool_module._evaluate_tasks_in_pool(
            (task,),
            _magemin_slot_wait_evaluate,
            max_workers=1,
            per_eval_timeout_seconds=0.05,
        )[0]
    finally:
        release_slots()


def _assert_magemin_slot_wait_stays_feasible(result: ScoredResult) -> None:
    assert result.feasible, 'MAGEMin slot waiting alone must not time out evaluation'


def test_optimizer_deadline_excludes_magemin_slot_wait(tmp_path, monkeypatch):
    result = _optimizer_result_after_magemin_slot_wait(tmp_path, monkeypatch)

    _assert_magemin_slot_wait_stays_feasible(result)


def test_optimizer_slot_wait_pin_fails_if_deadline_charges_plain_wall_time(
    tmp_path,
    monkeypatch,
):
    with monkeypatch.context() as mutation:
        mutation.setattr(
            engine_pool_module,
            '_accounted_engine_wait_seconds',
            lambda _path: 0.0,
        )
        result = _optimizer_result_after_magemin_slot_wait(
            tmp_path,
            monkeypatch,
        )

    with pytest.raises(AssertionError, match='MAGEMin slot waiting alone'):
        _assert_magemin_slot_wait_stays_feasible(result)


def test_requeued_optimizer_task_resets_accounted_wait_at_task_start(
    tmp_path: Path,
) -> None:
    task = replace(
        _pool_task(
            0,
            feedstock_id='lunar_mare_low_ti',
            stage0_subprocess_required=False,
        ),
        output_dir=str(tmp_path / 'requeued-task'),
    )
    counter_path = engine_pool_module._engine_wait_counter_path(task.output_dir)
    observed_at_entry = []
    observed_after_wait = []

    def evaluate_with_accounted_wait(
        patch,
        feedstock_id,
        fidelity,
        *,
        profile,
        candidate_id,
        output_dir,
        **kwargs,
    ):
        path = engine_pool_module._engine_wait_counter_path(output_dir)
        observed_at_entry.append(
            engine_pool_module._accounted_engine_wait_seconds(path)
        )
        if len(observed_at_entry) == 1:
            with engine_pool_module._account_engine_wait():
                time.sleep(0.02)
        observed_after_wait.append(
            engine_pool_module._accounted_engine_wait_seconds(path)
        )
        return _fake_evaluate(
            patch,
            feedstock_id,
            fidelity,
            profile=profile,
            candidate_id=candidate_id,
            output_dir=output_dir,
            **kwargs,
        )

    for _attempt in range(2):
        outcome = pool_module._evaluate_pool_task(task, evaluate_with_accounted_wait)
        assert outcome['kind'] == 'result'

    assert observed_at_entry == pytest.approx([0.0, 0.0])
    assert observed_after_wait[0] >= 0.015
    assert observed_after_wait[1] == pytest.approx(0.0)
    assert counter_path.exists()


def test_optimizer_timeout_record_keeps_wall_and_excluded_wait() -> None:
    task = _pool_task(
        0,
        feedstock_id='lunar_mare_low_ti',
        stage0_subprocess_required=False,
    )
    result = pool_module._timeout_result(
        task,
        timeout_seconds=0.1,
        elapsed_seconds=0.1,
        wall_seconds=0.7,
        excluded_wait_seconds=0.6,
    )

    margin = result.feasibility_margins['optimizer_eval_wall_timeout']
    assert margin.status_payload['wall_seconds'] == pytest.approx(0.7)
    assert margin.status_payload['excluded_wait_seconds'] == pytest.approx(0.6)
    assert result.run_reference is not None
    assert result.run_reference.trace['wall_seconds'] == pytest.approx(0.7)
    assert result.run_reference.trace['excluded_wait_seconds'] == pytest.approx(0.6)
    assert result.run_reference.trace['elapsed_seconds'] == pytest.approx(0.1)


def test_engine_worker_pool_timeout_evicts_only_hung_slot(tmp_path: Path) -> None:
    slow = replace(
        _pool_task(
            0,
            feedstock_id='lunar_mare_low_ti',
            stage0_subprocess_required=False,
            backend_name='internal-analytical',
        ),
        patch=_patch(50),
        candidate_id='slow',
        output_dir=str(tmp_path / 'slow'),
    )
    fast = replace(
        _pool_task(
            1,
            feedstock_id='lunar_mare_low_ti',
            stage0_subprocess_required=False,
            backend_name='internal-analytical',
        ),
        patch=_patch(2),
        candidate_id='fast',
        output_dir=str(tmp_path / 'fast'),
    )
    results = pool_module._evaluate_tasks_in_engine_worker_pool(
        (slow, fast),
        _slow_or_abort_evaluate,
        max_workers=2,
        per_eval_timeout_seconds=0.2,
        warm_runtime_spec=pool_module._WarmRuntimeSpec(
            backend_name=ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
            feedstock_id='lunar_mare_low_ti',
            stage0_subprocess_required=False,
        ),
    )

    assert results[0].run_reference.backend_status_reason == 'optimizer_eval_timeout'
    assert results[1].candidate_id == 'fast'


def test_engine_worker_pool_records_poisoned_candidate_and_runs_healthy_one(
    tmp_path: Path,
) -> None:
    profile = load_profile("data/optimize_profiles/hero/lunar_mare_low_ti.yaml")
    poisoned = PoisonedHourError(
        PoisonedHourState(
            hour=160,
            committed_transition_count=3,
            aborting_exception_summary=(
                "ProposalRejected: partial withdrawal from mixed-origin "
                "process.overhead_gas.Na requires an explicitly amalgamated pool"
            ),
            aborting_exception_type=ProposalRejected,
        )
    )
    tasks = (
        replace(
            _pool_task(
                0,
                feedstock_id="lunar_mare_low_ti",
                stage0_subprocess_required=False,
            ),
            profile=profile,
            candidate_id="poisoned",
            output_dir=str(tmp_path / "poisoned"),
        ),
        replace(
            _pool_task(
                1,
                feedstock_id="lunar_mare_low_ti",
                stage0_subprocess_required=False,
            ),
            profile=profile,
            candidate_id="healthy",
            output_dir=str(tmp_path / "healthy"),
        ),
    )

    class ImmediatePool:
        def submit(self, request: object, *, timeout_s: float) -> Future[object]:
            task, evaluate_fn = request
            future: Future[object] = Future()
            if task.candidate_id == "poisoned":
                future.set_exception(
                    EngineWorkerRemoteError(
                        "PoisonedHourError",
                        str(poisoned),
                        "remote simulator traceback",
                    )
                )
            else:
                result = evaluate_fn(
                    task.patch,
                    task.feedstock_id,
                    task.fidelity,
                    profile=task.profile,
                    candidate_id=task.candidate_id,
                    output_dir=task.output_dir,
                )
                future.set_result(
                    {"kind": "result", "index": task.index, "result": result}
                )
            return future

        def close(self, *, cancel_pending: bool) -> None:
            assert cancel_pending is False

    results = pool_module._evaluate_tasks_in_engine_worker_pool(
        tasks,
        _fake_evaluate,
        max_workers=2,
        per_eval_timeout_seconds=5.0,
        warm_runtime_spec=pool_module._WarmRuntimeSpec(
            backend_name=ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
            feedstock_id="lunar_mare_low_ti",
            stage0_subprocess_required=False,
        ),
        engine_worker_pool=ImmediatePool(),
    )

    assert results[0].candidate_id == "poisoned"
    assert results[0].failure_category is FailureCategory.PHYSICS_REFUSED
    assert results[0].failing_gates == ("physics_refusal",)
    refusal_detail = results[0].feasibility_margins["physics_refusal"].detail
    assert (
        "process.overhead_gas.Na requires an explicitly amalgamated pool"
        in refusal_detail
    )
    assert results[1].candidate_id == "healthy"
    assert results[1].feasible


def test_engine_worker_pool_remote_poison_keeps_normal_eval_identity(
    tmp_path: Path,
) -> None:
    profile = load_profile("data/optimize_profiles/hero/lunar_mare_low_ti.yaml")
    task = replace(
        _pool_task(
            0,
            feedstock_id="lunar_mare_low_ti",
            stage0_subprocess_required=False,
        ),
        profile=profile,
        candidate_id="poisoned",
        output_dir=str(tmp_path / "poisoned"),
    )
    detail = (
        "partial withdrawal from mixed-origin process.overhead_gas.Na "
        "requires an explicitly amalgamated pool"
    )

    class RejectingExecutor:
        def execute(self, _run_config: object) -> object:
            raise ProposalRejected(detail)

    expected = evaluate_module.evaluate(
        task.patch,
        task.feedstock_id,
        task.fidelity,
        profile=task.profile,
        candidate_id=task.candidate_id,
        executor=RejectingExecutor(),
    )

    class ImmediatePool:
        def submit(self, request: object, *, timeout_s: float) -> Future[object]:
            future: Future[object] = Future()
            future.set_exception(
                EngineWorkerRemoteError(
                    "ProposalRejected", detail, "remote simulator traceback"
                )
            )
            return future

        def close(self, *, cancel_pending: bool) -> None:
            assert cancel_pending is False

    result = pool_module._evaluate_tasks_in_engine_worker_pool(
        (task,),
        _fake_evaluate,
        max_workers=1,
        per_eval_timeout_seconds=5.0,
        warm_runtime_spec=pool_module._WarmRuntimeSpec(
            backend_name=ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
            feedstock_id="lunar_mare_low_ti",
            stage0_subprocess_required=False,
        ),
        engine_worker_pool=ImmediatePool(),
    )[0]

    assert result.failure_category is FailureCategory.PHYSICS_REFUSED
    assert result.eval_spec == expected.eval_spec
    assert result.cache_key == expected.cache_key


def test_engine_worker_pool_remote_backend_outage_still_aborts(
    tmp_path: Path,
) -> None:
    profile = load_profile("data/optimize_profiles/hero/lunar_mare_low_ti.yaml")
    task = replace(
        _pool_task(
            0,
            feedstock_id="lunar_mare_low_ti",
            stage0_subprocess_required=False,
        ),
        profile=profile,
        candidate_id="unavailable",
        output_dir=str(tmp_path / "unavailable"),
    )

    class ImmediatePool:
        def submit(self, request: object, *, timeout_s: float) -> Future[object]:
            future: Future[object] = Future()
            future.set_exception(
                EngineWorkerRemoteError(
                    "BackendUnavailableError", "engine missing", "remote traceback"
                )
            )
            return future

        def close(self, *, cancel_pending: bool) -> None:
            assert cancel_pending is True

    with pytest.raises(BackendUnavailableAbort):
        pool_module._evaluate_tasks_in_engine_worker_pool(
            (task,),
            _fake_evaluate,
            max_workers=1,
            per_eval_timeout_seconds=5.0,
            warm_runtime_spec=pool_module._WarmRuntimeSpec(
                backend_name=ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
                feedstock_id="lunar_mare_low_ti",
                stage0_subprocess_required=False,
            ),
            engine_worker_pool=ImmediatePool(),
        )


def test_engine_worker_pool_classifies_poison_before_worker_transport(
    tmp_path: Path,
) -> None:
    profile = load_profile("data/optimize_profiles/hero/lunar_mare_low_ti.yaml")
    tasks = tuple(
        replace(
            _pool_task(
                index,
                feedstock_id="lunar_mare_low_ti",
                stage0_subprocess_required=False,
            ),
            profile=pool_module._plain_value_for_process_pool(profile),
            candidate_id=candidate_id,
            output_dir=str(tmp_path / candidate_id),
        )
        for index, candidate_id in enumerate(("poisoned", "healthy"))
    )
    warm_runtime_spec = pool_module._WarmRuntimeSpec(
        backend_name=ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        feedstock_id="lunar_mare_low_ti",
        stage0_subprocess_required=False,
    )
    engine_worker_pool = pool_module._create_engine_worker_pool(
        max_workers=2,
        timeout_seconds=30.0,
        warm_runtime_spec=warm_runtime_spec,
    )

    results = pool_module._evaluate_tasks_in_engine_worker_pool(
        tasks,
        _poison_one_pool_candidate,
        max_workers=2,
        per_eval_timeout_seconds=30.0,
        warm_runtime_spec=warm_runtime_spec,
        engine_worker_pool=engine_worker_pool,
    )

    assert results[0].candidate_id == "poisoned"
    assert results[0].failure_category is FailureCategory.PHYSICS_REFUSED
    assert results[0].failing_gates == ("physics_refusal",)
    assert results[1].candidate_id == "healthy"
    assert results[1].feasible


def _grandchild_then_hang_evaluate(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
    output_dir: str,
    **kwargs: object,
) -> ScoredResult:
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    survivor = out / "grandchild-survived.txt"
    subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import pathlib, sys, time; "
                "time.sleep(1.0); "
                "pathlib.Path(sys.argv[1]).write_text('alive', encoding='utf-8')"
            ),
            str(survivor),
        ],
        start_new_session=True,
    )
    time.sleep(5.0)
    return _fake_evaluate(
        patch,
        feedstock_id,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
        output_dir=output_dir,
        **kwargs,
    )


# Reap-test timing budget. 2026-08-29: the committed values were
# limit=2.0 / child=3.0 / hang=5.0 / post-wait=1.3, which is knife-edge in BOTH
# directions, and the second direction is the dangerous one.
#
#   FAIL-LOUD edge: the post-reap eval must finish inside the limit. Measured
#   on an idle laptop by bracketing (limit 2.0 -> timed out at 2.001 s; limit
#   2.5 and 3.0 -> passed), so its true cost is 2.0-2.5 s against a 2.0 s
#   limit. The test's own comment budgeted "~0.8s under load". The cost has
#   grown ~3x past what the bound was chosen for, so the bound now fails on an
#   IDLE machine, never mind a loaded one.
#
#   VACUOUS-PASS edge: the survivor assertion runs at limit + post-wait =
#   3.3 s, and an unreaped child wrote at 3.0 s. That is 0.3 s of margin. Any
#   scheduling jitter puts the assertion BEFORE the write, so a broken reaper
#   would leave no file and the test would pass while proving nothing. A
#   vacuous pass is worse than the flake, because it is silent.
#
# The fix is to scale the fixtures apart, not to nudge one bound. THREE
# ordering constraints, and the child sleep is bounded on BOTH sides -- a first
# attempt here set CHILD below LIMIT, which made the child finish and write its
# file BEFORE the reaper ever acted, turning a green test red for a reason that
# had nothing to do with reaping:
#
#   post_reap_eval_cost (2.0-2.5 s idle; allow ~4x for 24-way xdist
#       self-contention) < LIMIT (15 s)
#           -> eval[1] recovers on the replacement worker. Fail-loud edge.
#   LIMIT (15 s) < HANG (30 s)
#           -> eval[0] is still hanging when the wall fires, so it times out.
#   LIMIT (15 s) < CHILD (20 s) < LIMIT + POST_WAIT (30 s)
#           -> the child is STILL ALIVE at reap time, so killing it is what
#              stops the file appearing (5 s margin); and if the reaper misses
#              it, the child writes at 20 s and the assertion at 30 s sees the
#              file (10 s margin). Both halves are needed: violate the left and
#              the reaper is never tested, violate the right and a broken
#              reaper passes silently.
#
# Test wall: 15 (eval[0] killed) + ~2.5 (eval[1]) + 15 (post-wait) + spawn
# overhead ~= 35 s, so the per-test timeout goes 10 -> 120 to stay clear of the
# same class of margin failure. Still under the 300 s global default, so this
# needs no suite-shape roster entry.
_REAP_LIMIT_S = 15.0
_REAP_HANG_S = 30.0
_REAP_CHILD_SLEEP_S = 20.0
_REAP_POST_WAIT_S = 15.0


def _normal_child_then_hang_evaluate(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
    output_dir: str,
    **kwargs: object,
) -> ScoredResult:
    value = _patch_signal(patch)
    if value != 1:
        return _fake_evaluate(
            patch,
            feedstock_id,
            fidelity,
            profile=profile,
            candidate_id=candidate_id,
            output_dir=output_dir,
            **kwargs,
        )
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    survivor = out / "normal-child-survived.txt"
    pid_log = out / "normal-child.pid"
    subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import os, pathlib, sys, time; "
                # Record the pid FIRST, before any sleep. "The survivor file
                # was not written" is a weak oracle -- it is satisfied by a
                # child that was merely SIGSTOPped and leaked, because a
                # stopped process never reaches its write. The pid lets the
                # test assert the child is GONE rather than just quiet.
                "pathlib.Path(sys.argv[2]).write_text("
                "str(os.getpid()), encoding='utf-8'); "
                # Then sleep, then write. If the reaper kills this child the
                # file never appears; if the reaper MISSES it, the file must
                # appear before the assertion runs, or that assertion proves
                # nothing. See _REAP_* derivation above the test.
                f"time.sleep({_REAP_CHILD_SLEEP_S}); "
                "pathlib.Path(sys.argv[1]).write_text('alive', encoding='utf-8')"
            ),
            str(survivor),
            str(pid_log),
        ],
    )
    time.sleep(_REAP_HANG_S)
    return _fake_evaluate(
        patch,
        feedstock_id,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
        output_dir=output_dir,
        **kwargs,
    )


def _hard_crash_evaluate(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
    **_: object,
) -> ScoredResult:
    os._exit(7)


def _float_reduction_evaluate(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
    output_dir: str,
    **_: object,
) -> ScoredResult:
    value = _patch_signal(patch)
    try:
        import numpy as np

        vector = np.linspace(0.1, 1.0, 32, dtype=np.float64) * float(value)
        total = float(np.dot(vector, vector[::-1]))
    except ImportError:
        total = sum((0.1 + index / 31 * 0.9) * value for index in range(32))
    spec = _spec(patch, feedstock_id, fidelity, profile)
    return ScoredResult(
        candidate_id=candidate_id,
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=ObjectiveVector(
            (ObjectiveValue("reduction_total", "maximize", total, "arb", 0),)
        ),
        feasibility_margins={"pool_gate": _margin(value)},
        run_reference=RunReference(
            status="ok",
            trace={"value": value, "total": total, "output_dir": output_dir},
            product_summary={"reduction_total": total},
        ),
        notes=("float sentinel",),
    )


def _mappingproxy_profile_evaluate(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
    output_dir: str,
    **kwargs: object,
) -> ScoredResult:
    assert not _contains_mappingproxy(profile)
    return _fake_evaluate(
        patch,
        feedstock_id,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
        output_dir=output_dir,
        **kwargs,
    )


def _runtime_probe_evaluate(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
    output_dir: str,
    worker_runtime: object | None = None,
    **kwargs: object,
) -> ScoredResult:
    assert worker_runtime is not None
    assert getattr(worker_runtime, "feedstock_id", None) == "lunar_mare_low_ti"
    assert getattr(worker_runtime, "stage0_subprocess_required", None) is True
    return _fake_evaluate(
        patch,
        feedstock_id,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
        output_dir=output_dir,
        **kwargs,
    )


def _spec(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    profile: dict[str, object],
) -> EvalSpec:
    return EvalSpec(
        # Real allowlist-v12 patches: production recipe_id resolves conditionals
        # and must remain the identity path (no synthetic carve-out).
        recipe_id=patch.recipe_id(recipe_schema_version="pool-test-schema"),
        feedstock_recipe_digest="feedstock-recipe-digest",
        feedstock_id=feedstock_id,
        profile_id=str(profile.get("profile_id") or profile["id"]),
        fidelity=fidelity,
        code_version="pool-test-code",
        data_digests=_DATA_DIGESTS,
        campaign="C0",
        hours=2,
        mass_kg=10.0,
        additives_kg={},
        track="pyrolysis",
        backend_name="internal-analytical",
        runtime_campaign_overrides={},
        chemistry_kernel={},
    )


def _contains_mappingproxy(value: object) -> bool:
    if isinstance(value, MappingProxyType):
        return True
    if isinstance(value, dict):
        return any(
            _contains_mappingproxy(key) or _contains_mappingproxy(child)
            for key, child in value.items()
        )
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(_contains_mappingproxy(child) for child in value)
    return False


def _margin(value: int) -> GateMargin:
    threshold = ThresholdSpec(
        id="pool_gate",
        value=0.0,
        units="kg",
        source="profile",
        source_ref="test_optimizer_pool",
    )
    return GateMargin(
        gate="pool_gate",
        feasible=True,
        margin=float(value),
        threshold=threshold,
        observed=float(value),
        detail="deterministic fake",
    )


def test_process_pool_matches_serial_deterministic_view(tmp_path: Path) -> None:
    pin_worker_env()
    profile = _profile()
    requests = [
        PoolEvaluationRequest(_patch(1), "lunar_mare_low_ti", "fast", candidate_id="a"),
        PoolEvaluationRequest(_patch(2), "lunar_mare_low_ti", "fast", candidate_id="b"),
    ]
    serial = [
        _fake_evaluate(
            request.patch,
            request.feedstock_id,
            request.fidelity,
            profile=profile,
            candidate_id=request.candidate_id,
            output_dir=str(tmp_path / "serial" / str(request.candidate_id)),
        )
        for request in requests
    ]

    pooled = evaluate_batch(
        requests,
        profile=profile,
        max_workers=2,
        output_root=tmp_path / "pool",
        evaluate_fn=_fake_evaluate,
    )

    serial_views = {result.candidate_id: deterministic_result_view(result) for result in serial}
    pooled_views = {result.candidate_id: deterministic_result_view(result) for result in pooled}
    assert pooled_views == serial_views
    assert json.dumps(
        pooled_views, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8") == json.dumps(
        serial_views, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


@pytest.mark.cpu_budget(15)
def test_spinel_feedstock_pool_warm_path_returns_with_subprocess_route(
    tmp_path: Path,
) -> None:
    profile = _profile()
    requests = [
        PoolEvaluationRequest(
            _patch(1),
            "lunar_mare_low_ti",
            "fast",
            candidate_id="spinel-route",
        )
    ]

    results = evaluate_batch(
        requests,
        profile=profile,
        max_workers=1,
        output_root=tmp_path,
        evaluate_fn=_runtime_probe_evaluate,
    )

    assert len(results) == 1
    assert results[0].candidate_id == "spinel-route"


def test_pool_preserves_input_order_under_reversed_completion(tmp_path: Path) -> None:
    requests = [
        PoolEvaluationRequest(_patch(1), "lunar_mare_low_ti", "fast", candidate_id="slow"),
        PoolEvaluationRequest(_patch(2), "lunar_mare_low_ti", "fast", candidate_id="fast"),
    ]

    results = evaluate_batch(
        requests,
        profile=_profile(),
        max_workers=2,
        output_root=tmp_path,
        evaluate_fn=_sleepy_evaluate,
    )

    assert [result.candidate_id for result in results] == ["slow", "fast"]


def test_pool_records_thermal_admission_refusals_and_continues(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from simulator.config import load_config_bundle

    bundle = load_config_bundle()
    setpoints = dict(bundle.setpoints)
    setpoints.update({
        "furnace_material": "dense_alumina_continuous",
        "furnace_max_T_C": 2200.0,
    })
    monkeypatch.setattr(
        evaluate_module,
        "load_config_bundle",
        lambda *args, **kwargs: replace(bundle, setpoints=setpoints),
    )
    monkeypatch.setattr(pool_module, "_is_picklable", lambda value: False)

    def direct_supervisor(
        task: pool_module._PoolTask,
        evaluate_fn: Callable[..., ScoredResult],
        *,
        warm_runtime_spec: object,
        per_eval_timeout_seconds: float | None,
    ) -> dict[str, object]:
        del warm_runtime_spec, per_eval_timeout_seconds
        result = evaluate_fn(
            task.patch,
            task.feedstock_id,
            task.fidelity,
            profile=task.profile,
            candidate_id=task.candidate_id,
            output_dir=task.output_dir,
            constraints=task.constraints,
            schema=task.schema,
            **dict(task.evaluator_kwargs or {}),
        )
        return {"kind": "result", "index": task.index, "result": result}

    monkeypatch.setattr(pool_module, "_evaluate_task_supervised", direct_supervisor)

    def profile(
        high_C: float | None,
        *,
        lab_schedule: dict[str, object] | None = None,
    ) -> dict[str, object]:
        campaign_patch: dict[str, object] = {"p_total_mbar_default": 10.0}
        if high_C is not None:
            campaign_patch.update({
                "temp_range_C": [1600.0, high_C],
                "duration_h": 18,
            })
        run_options: dict[str, object] = {
            "campaign": "C2A_continuous",
            "hours": 18 if lab_schedule is None else int(float(lab_schedule["duration_h"])),
            "mass_kg": 1000.0,
            "backend_name": "internal-analytical",
        }
        if lab_schedule is not None:
            run_options["lab_schedule"] = lab_schedule
        return {
            "profile_id": (
                f"pool-c2a-window-{high_C:g}"
                if high_C is not None
                else "pool-c2a-lab-schedule"
            ),
            "profile_schema_version": "profile-schema-v1",
            "feedstock": "lunar_mare_low_ti",
            "objectives": [
                {
                    "metric": "oxygen_kg",
                    "sense": "maximize",
                    "units": "kg",
                    "weight": 1.0,
                    "rationale": "test oxygen objective evidence",
                }
            ],
            "constraints": {"gates": ["delivered_stream_purity"]},
            "seed_recipes": [
                {
                    "id": "seed",
                    "source_campaign": "C2A_continuous",
                    "patch": {
                        "campaigns": {
                            "C2A_continuous": campaign_patch
                        }
                    },
                }
            ],
            "run": run_options,
            "fidelities": {
                "internal-analytical": {"backend_name": "internal-analytical"}
            },
        }

    lab_schedule: dict[str, object] = {
        "id": "pool-lab-schedule",
        "duration_h": 2.0,
        "interpolation": "piecewise_linear",
        "interpolation_source_class": "assumption_with_sensitivity_marker",
        "interpolation_citation_id": "test",
        "interpolation_extraction_note": "test-declared piecewise schedule",
        "furnace_ceiling_C": 1800.0,
        "melt_temperature_C": [
            {"t_h": 0.0, "value": 25.0, "unit": "C"},
            {"t_h": 1.0, "value": 1800.0, "unit": "C"},
            {"t_h": 2.0, "value": 1600.0, "unit": "C"},
        ],
        "chamber_pressure_mbar": [
            {"t_h": 0.0, "value": 13.0, "unit": "mbar"},
            {"t_h": 1.0, "value": 14.0, "unit": "mbar"},
            {"t_h": 2.0, "value": 15.0, "unit": "mbar"},
        ],
        "gas_boundary": {
            "background_gas": {
                "species": "Ar",
                "mole_fraction": 1.0,
                "source_class": "literature_sidecar",
                "source_ref": "test-methods",
            },
            "imposed_flow": {
                "value": 0.3,
                "unit": "NL_min",
                "source_class": "literature_sidecar",
                "source_ref": "test-methods",
            },
            "pressure_control": {
                "mode": "flow_through_with_pump",
                "source_class": "literature_sidecar",
                "source_ref": "test-methods",
            },
        },
    }

    requests = [
        PoolEvaluationRequest(
            RecipePatch({}),
            "lunar_mare_low_ti",
            "internal-analytical",
            profile=profile(1800.0),
            candidate_id="over-limit",
        ),
        PoolEvaluationRequest(
            RecipePatch({}),
            "lunar_mare_low_ti",
            "internal-analytical",
            profile=profile(None, lab_schedule=lab_schedule),
            candidate_id="lab-over-limit",
        ),
        PoolEvaluationRequest(
            RecipePatch({("campaigns", "C2A_continuous", "max_hold_hr"): 18}),
            "lunar_mare_low_ti",
            "internal-analytical",
            profile=profile(1600.0),
            candidate_id="over-max-hold",
        ),
        PoolEvaluationRequest(
            _patch(2),
            "lunar_mare_low_ti",
            "internal-analytical",
            profile=profile(1600.0),
            candidate_id="within-limit",
        ),
    ]

    results = evaluate_batch(
        requests,
        max_workers=2,
        output_root=tmp_path,
        evaluate_fn=_thermal_refusal_then_fake_evaluate,
    )

    assert [result.candidate_id for result in results] == [
        "over-limit",
        "lab-over-limit",
        "over-max-hold",
        "within-limit",
    ]
    for result in results[:3]:
        assert result.failure_category is FailureCategory.INVALID_PATCH
        assert result.eval_spec is None
        assert result.objectives is None
    assert "lab_schedule_temperature_exceeds_furnace_material" in results[1].notes[0]
    assert "thermal_window_recipe_local_max_hold_hr refusal" in results[2].notes[0]
    assert results[3].feasible is True


@pytest.mark.cpu_budget(10)
@pytest.mark.timeout(10)
def test_process_pool_timeout_records_failure_and_continues(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Production wall timeout is unfinished work, never engine absence.

    ``_timeout_result`` emits ``not_converged`` plus the specific timeout reason.
    This intentionally fails for ``unavailable`` or any correct-but-different
    status token: the closed vocabulary requires ``not_converged``, and the
    direct abort-gate call proves the emitted reference cannot mint absence.
    """
    class FakeExecutor:
        def __init__(self, *, max_workers: int | None, initializer: object) -> None:
            self.max_workers = max_workers
            self.initializer = initializer
            self._processes: dict[int, object] = {}

        def submit(self, fn: object, task: object, evaluate_fn: object) -> Future[object]:
            future: Future[object] = Future()
            if getattr(task, "candidate_id", None) == "slow":
                _mark_fake_eval_started(task)
                return future
            future.set_result(fn(task, evaluate_fn))
            return future

        def shutdown(self, *, wait: bool, cancel_futures: bool) -> None:
            return None

    def fake_wait(
        futures: object, *, return_when: object, timeout: object = None
    ) -> tuple[set[Future[object]], set[Future[object]]]:
        del return_when
        done = {future for future in futures if future.done()}
        if not done and timeout:
            time.sleep(float(timeout))
        return done, set()

    monkeypatch.setattr(pool_module, "ProcessPoolExecutor", FakeExecutor)
    monkeypatch.setattr(pool_module, "wait", fake_wait)

    profile = _profile()
    profile["run"] = dict(profile["run"])
    profile["run"]["backend_name"] = "alphamelts"
    slow_patch = _patch(50)
    requests = [
        PoolEvaluationRequest(slow_patch, "lunar_mare_low_ti", "fast", candidate_id="slow"),
        PoolEvaluationRequest(_patch(2), "lunar_mare_low_ti", "fast", candidate_id="fast"),
    ]

    results = evaluate_batch(
        requests,
        profile=profile,
        max_workers=1,
        output_root=tmp_path,
        evaluate_fn=_slow_or_abort_evaluate,
        per_eval_timeout_seconds=0.2,
    )

    assert [result.candidate_id for result in results] == ["slow", "fast"]
    assert results[0].failure_category is FailureCategory.TIMEOUT
    assert results[0].run_reference is not None
    assert results[0].run_reference.reason == "optimizer_eval_timeout"
    assert results[0].run_reference.backend_status == "not_converged"
    assert results[0].run_reference.trace["backend_status"] == "not_converged"
    timeout_spec = replace(
        _spec(slow_patch, "lunar_mare_low_ti", "fast", profile),
        backend_name="alphamelts",
    )
    evaluate_module._abort_on_non_authoritative_backend_status(
        results[0].run_reference,
        spec=timeout_spec,
        patch=slow_patch,
        candidate_id="slow",
        key="wall-timeout-regression",
    )
    assert results[1].feasible is True
    assert results[1].failure_category is None


def test_process_pool_timeout_records_failure_with_fake_executor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeExecutor:
        def __init__(self, *, max_workers: int | None, initializer: object) -> None:
            self.max_workers = max_workers
            self.initializer = initializer
            self._processes: dict[int, object] = {}
            self.shutdown_calls: list[dict[str, object]] = []

        def submit(self, fn: object, task: object, evaluate_fn: object) -> Future[object]:
            future: Future[object] = Future()
            if getattr(task, "candidate_id", None) == "slow":
                _mark_fake_eval_started(task)
                return future
            future.set_result(fn(task, evaluate_fn))
            return future

        def shutdown(self, *, wait: bool, cancel_futures: bool) -> None:
            self.shutdown_calls.append({"wait": wait, "cancel_futures": cancel_futures})

    def fake_wait(
        futures: object, *, return_when: object, timeout: object = None
    ) -> tuple[set[Future[object]], set[Future[object]]]:
        del return_when
        done = {future for future in futures if future.done()}
        if not done and timeout:
            time.sleep(float(timeout))
        return done, set()

    monkeypatch.setattr(pool_module, "ProcessPoolExecutor", FakeExecutor)
    monkeypatch.setattr(pool_module, "wait", fake_wait)

    results = evaluate_batch(
        [
            PoolEvaluationRequest(_patch(50), "lunar_mare_low_ti", "fast", candidate_id="slow"),
            PoolEvaluationRequest(_patch(2), "lunar_mare_low_ti", "fast", candidate_id="fast-a"),
            PoolEvaluationRequest(_patch(3), "lunar_mare_low_ti", "fast", candidate_id="fast-b"),
        ],
        profile=_profile(),
        max_workers=1,
        output_root=tmp_path,
        evaluate_fn=_slow_or_abort_evaluate,
        per_eval_timeout_seconds=0.01,
    )

    assert [result.candidate_id for result in results] == ["slow", "fast-a", "fast-b"]
    assert results[0].failure_category is FailureCategory.TIMEOUT
    assert [result.feasible for result in results[1:]] == [True, True]


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "0", "-1"])
def test_eval_timeout_env_refuses_non_finite_or_non_positive_values(
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
) -> None:
    monkeypatch.setenv(pool_module.EVAL_TIMEOUT_ENV, raw)

    with pytest.raises(ValueError, match="finite and positive"):
        pool_module.resolve_eval_timeout_seconds()


@pytest.mark.serial  # red under -n auto trains 11-12, green -n0 serial rerun 2026-08-02, timeout/subprocess-timing class
@pytest.mark.xdist_group("serial")
def test_process_pool_timeout_abort_includes_requeued_child_pid_logs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured_extra_pids: list[tuple[int, ...]] = []

    class FakeExecutor:
        def __init__(self, *, max_workers: int | None, initializer: object) -> None:
            self.max_workers = max_workers
            self.initializer = initializer
            self._processes: dict[int, object] = {}

        def submit(self, fn: object, task: object, evaluate_fn: object) -> Future[object]:
            log_path = Path(task.output_dir) / ".child-pids"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            if task.candidate_id == "slow":
                _mark_fake_eval_started(task)
                log_path.write_text("1111\n", encoding="utf-8")
                return Future()
            if task.candidate_id == "requeued":
                _mark_fake_eval_started(task)
                log_path.write_text("2222\n", encoding="utf-8")
                return Future()
            future: Future[object] = Future()
            future.set_result(fn(task, evaluate_fn))
            return future

        def shutdown(self, *, wait: bool, cancel_futures: bool) -> None:
            return None

    def fake_wait(
        futures: object, *, return_when: object, timeout: object = None
    ) -> tuple[set[Future[object]], set[Future[object]]]:
        del return_when
        if timeout:
            time.sleep(float(timeout))
        return set(), set()

    def fake_abort_executor(
        executor: object,
        futures: object,
        abort: BaseException,
        *,
        extra_pids: tuple[int, ...] = (),
    ) -> bool:
        del executor, futures, abort
        captured_extra_pids.append(tuple(extra_pids))
        raise RuntimeError("stop after first abort")

    monkeypatch.setattr(pool_module, "ProcessPoolExecutor", FakeExecutor)
    monkeypatch.setattr(pool_module, "wait", fake_wait)
    monkeypatch.setattr(pool_module, "_best_effort_abort_executor", fake_abort_executor)

    with pytest.raises(RuntimeError, match="stop after first abort"):
        evaluate_batch(
            [
                PoolEvaluationRequest(
                    _patch(50), "lunar_mare_low_ti", "fast", candidate_id="slow"
                ),
                PoolEvaluationRequest(
                    _patch(51), "lunar_mare_low_ti", "fast", candidate_id="requeued"
                ),
            ],
            profile=_profile(),
            max_workers=2,
            output_root=tmp_path,
            evaluate_fn=_slow_or_abort_evaluate,
            per_eval_timeout_seconds=0.01,
        )

    assert captured_extra_pids
    assert {1111, 2222}.issubset(set(captured_extra_pids[0]))


@pytest.mark.cpu_budget(50)
@pytest.mark.timeout(50)
def test_pool_unavailable_serial_fallback_timeout_records_and_continues(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def unavailable_executor(*, max_workers: int | None, initializer: object) -> object:
        raise PermissionError("sandbox denies process pool")

    monkeypatch.setattr(pool_module, "ProcessPoolExecutor", unavailable_executor)

    results = evaluate_batch(
        [
            PoolEvaluationRequest(_patch(50), "lunar_mare_low_ti", "fast", candidate_id="slow"),
            PoolEvaluationRequest(_patch(2), "lunar_mare_low_ti", "fast", candidate_id="fast"),
        ],
        profile=_profile(),
        max_workers=2,
        output_root=tmp_path / "pool",
        evaluate_fn=_slow_or_abort_evaluate,
        per_eval_timeout_seconds=15.0,
    )

    assert [result.candidate_id for result in results] == ["slow", "fast"]
    assert results[0].failure_category is FailureCategory.TIMEOUT
    assert results[0].run_reference is not None
    assert results[0].run_reference.reason == "optimizer_eval_timeout"
    assert results[1].feasible is True
    assert not (tmp_path / "pool" / "eval-000000" / "artifact.txt").exists()


@pytest.mark.cpu_budget(10)
@pytest.mark.timeout(10)
def test_process_pool_timeout_kills_worker_process_group(
    tmp_path: Path,
    spawnable_process_pool: None,
) -> None:
    results = evaluate_batch(
        [
            PoolEvaluationRequest(
                _patch(1),
                "lunar_mare_low_ti",
                "fast",
                candidate_id="spawns-child",
            )
        ],
        profile=_profile(),
        max_workers=1,
        output_root=tmp_path,
        evaluate_fn=_grandchild_then_hang_evaluate,
        per_eval_timeout_seconds=0.2,
    )

    time.sleep(1.2)
    assert results[0].failure_category is FailureCategory.TIMEOUT
    assert not (tmp_path / "eval-000000" / "grandchild-survived.txt").exists()


@pytest.mark.serial  # red under -n auto trains 11-12, green -n0 serial rerun 2026-08-02, timeout/subprocess-timing class
@pytest.mark.xdist_group("serial")
@pytest.mark.cpu_budget(120)
@pytest.mark.timeout(120)
def test_process_pool_timeout_reaps_normal_subprocess_child(
    tmp_path: Path,
    spawnable_process_pool: None,
) -> None:
    # Timing budget and its derivation live at _REAP_LIMIT_S above. In short:
    # eval[0] hangs and must be killed; eval[1] must then recover on the replacement
    # worker in the single-slot pool; and an UNREAPED child must still write its survivor file
    # before the assertion, or that assertion is vacuous.
    results = evaluate_batch(
        [
            PoolEvaluationRequest(
                _patch(1),
                "lunar_mare_low_ti",
                "fast",
                candidate_id="spawns-normal-child",
            ),
            PoolEvaluationRequest(
                _patch(2),
                "lunar_mare_low_ti",
                "fast",
                candidate_id="fast-after-timeout",
            ),
        ],
        profile=_profile(),
        max_workers=1,
        output_root=tmp_path,
        evaluate_fn=_normal_child_then_hang_evaluate,
        per_eval_timeout_seconds=_REAP_LIMIT_S,
    )

    time.sleep(_REAP_POST_WAIT_S)
    assert [result.candidate_id for result in results] == [
        "spawns-normal-child",
        "fast-after-timeout",
    ]
    assert results[0].failure_category is FailureCategory.TIMEOUT
    assert results[0].run_reference is not None
    assert results[0].run_reference.reason == "optimizer_eval_timeout"
    assert results[1].feasible is True
    assert results[1].failure_category is None
    assert not (tmp_path / "eval-000000" / "normal-child-survived.txt").exists()

    # ...and the child must be GONE, not merely silent. 2026-08-29: with only
    # the survivor-file assertion above, this test passed against a reaper
    # broken at four sites (process-group kill downgraded to a single-pid
    # kill, every descendant sweep disabled). It passed because the reaper's
    # SIGSTOP still froze the child, and a frozen child never reaches its
    # write -- so the oracle could not tell "reaped" from "leaked but
    # stopped", which is arguably the worse outcome of the two.
    # os.kill(pid, 0) succeeds on a stopped process and raises
    # ProcessLookupError only when the pid is really gone.
    pid_log = tmp_path / "eval-000000" / "normal-child.pid"
    assert pid_log.exists(), 'child never recorded its pid; fixture is broken'
    child_pid = int(pid_log.read_text(encoding='utf-8'))
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


@pytest.mark.cpu_budget(10)
@pytest.mark.timeout(10)
def test_pool_process_termination_kills_child_process_group(tmp_path: Path) -> None:
    survivor = tmp_path / "pool-grandchild-survived.txt"
    child_pid_log = tmp_path / "pool-grandchild.pid"
    script = (
        "import subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', "
        "\"import pathlib, sys, time; time.sleep(1.0); "
        "pathlib.Path(sys.argv[1]).write_text('alive', encoding='utf-8')\", "
        f"{str(survivor)!r}], start_new_session=True); "
        f"open({str(child_pid_log)!r}, 'w', encoding='utf-8').write(str(child.pid)); "
        "time.sleep(5.0)"
    )
    popen = subprocess.Popen([sys.executable, "-c", script], start_new_session=True)

    class ProcessAdapter:
        pid = popen.pid

        def is_alive(self) -> bool:
            return popen.poll() is None

        def join(self, timeout: float | None = None) -> None:
            try:
                popen.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                return

        def terminate(self) -> None:
            popen.terminate()

        def kill(self) -> None:
            popen.kill()

    deadline = time.monotonic() + 2.0
    while not child_pid_log.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    child_pid = int(child_pid_log.read_text(encoding="utf-8"))
    pool_module._terminate_pool_process(ProcessAdapter(), extra_pids=(child_pid,))
    time.sleep(1.2)

    assert popen.poll() is not None
    assert not survivor.exists()


def test_pgrep_process_tree_scan_respects_snapshot_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "psutil", None)
    observed_timeouts: list[float] = []

    def fake_run(
        args: list[str],
        *,
        check: bool,
        capture_output: bool,
        text: bool,
        timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        del check, capture_output, text
        observed_timeouts.append(float(timeout))
        raise subprocess.TimeoutExpired(args, timeout)

    monkeypatch.setattr(pool_module.subprocess, "run", fake_run)

    started = time.monotonic()
    found = pool_module._process_tree_pids(999_999, deadline=started + 0.05)

    assert found == ()
    assert observed_timeouts
    assert max(observed_timeouts) <= 0.05
    assert time.monotonic() - started < 0.25


def test_pgrep_process_tree_discovers_root_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(
        args: list[str],
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        del kwargs
        output = "202\n" if args[-1] == "101" else ""
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(pool_module.subprocess, "run", fake_run)

    assert pool_module._process_tree_pids_via_pgrep(101) == (202,)


def test_pgrep_process_tree_retries_child_timeout_and_discovers_grandchild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    child_calls = 0

    def fake_run(
        args: list[str],
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal child_calls
        timeout = float(kwargs["timeout"])
        if args[-1] == "202":
            child_calls += 1
            if child_calls == 1:
                raise subprocess.TimeoutExpired(args, timeout)
            return subprocess.CompletedProcess(args, 0, "303\n", "")
        output = "202\n" if args[-1] == "101" else ""
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(pool_module.subprocess, "run", fake_run)

    assert pool_module._process_tree_pids_via_pgrep(
        101,
        deadline=time.monotonic() + 1.0,
    ) == (202, 303)
    assert child_calls == 2


def test_descendant_snapshot_retry_discovers_grandchild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 0.0
    scans = 0

    def fake_monotonic() -> float:
        return now

    def fake_sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def fake_process_tree_pids(
        root_pid: int,
        *,
        deadline: float | None = None,
    ) -> tuple[int, ...]:
        nonlocal scans
        assert root_pid == 101
        assert deadline == pytest.approx(0.05)
        scans += 1
        return (202,) if scans == 1 else (202, 303)

    monkeypatch.setattr(pool_module, "_DESCENDANT_SNAPSHOT_SECONDS", 0.05)
    patch_module_time(
        monkeypatch,
        pool_module,
        monotonic=fake_monotonic,
        sleep=fake_sleep,
    )
    monkeypatch.setattr(pool_module, "_process_tree_pids", fake_process_tree_pids)

    found = pool_module._snapshot_descendant_pids(101)

    assert scans >= 2
    assert found == (202, 303)


def test_descendant_snapshot_merges_tracked_and_discovered_pids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scans: list[int] = []

    def fake_process_tree_pids(
        root_pid: int,
        *,
        deadline: float | None = None,
    ) -> tuple[int, ...]:
        assert deadline is not None
        scans.append(root_pid)
        return (303,)

    monkeypatch.setattr(pool_module, "_process_tree_pids", fake_process_tree_pids)

    found = pool_module._snapshot_descendant_pids(101, extra_pids=(202,))

    assert len(scans) >= 2
    assert set(scans) == {101}
    assert found == (202, 303)


@pytest.mark.cpu_budget(10)
@pytest.mark.timeout(10)
def test_cleanup_deadline_expiry_reclaims_tracked_straggler_and_worker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    survivor = tmp_path / "tracked-straggler-survived.txt"
    straggler = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import pathlib, sys, time; "
                "time.sleep(1.0); "
                "pathlib.Path(sys.argv[1]).write_text('alive', encoding='utf-8')"
            ),
            str(survivor),
        ],
        start_new_session=True,
    )
    worker = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30.0)"],
        start_new_session=True,
    )
    monkeypatch.setattr(
        pool_module,
        "_process_tree_pids",
        lambda root_pid, *, deadline=None: (),
    )

    class ProcessAdapter:
        pid = worker.pid

        def is_alive(self) -> bool:
            return worker.poll() is None

        def join(self, timeout: float | None = None) -> None:
            try:
                worker.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                return

        def terminate(self) -> None:
            worker.terminate()

        def kill(self) -> None:
            worker.kill()

    try:
        pool_module._terminate_pool_process(ProcessAdapter(), extra_pids=(straggler.pid,))
        deadline = time.monotonic() + 2.0
        while (
            (worker.poll() is None or straggler.poll() is None)
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        time.sleep(1.1)

        assert worker.poll() is not None
        assert straggler.poll() is not None
        assert not survivor.exists()
    finally:
        for process in (worker, straggler):
            if process.poll() is None:
                process.kill()
                process.wait(timeout=_RENDEZVOUS_TIMEOUT_S)


def test_hashseed_result_view_rejects_or_normalizes_unordered_fields() -> None:
    code = """
import json
from simulator.optimize.determinism import deterministic_result_view
from simulator.optimize.evaluate import FailureCategory, ScoredResult

try:
    result = ScoredResult(
        candidate_id=None,
        eval_spec=None,
        cache_key=None,
        feasible=False,
        failure_category=FailureCategory.INFEASIBLE_RECIPE,
        failing_gates={"furnace_temperature", "coating"},
        notes={"beta", "alpha"},
    )
except TypeError as exc:
    print(json.dumps({"kind": "rejected", "message": str(exc)}))
else:
    print(json.dumps({"kind": "view", "view": deterministic_result_view(result)}))
"""
    outputs = []
    for seed in ("1", "987654"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        completed = subprocess.run(
            [sys.executable, "-c", code],
            check=True,
            cwd=Path(__file__).resolve().parents[1],
            env=env,
            text=True,
            capture_output=True,
            timeout=10,
        )
        outputs.append(json.loads(completed.stdout))

    assert outputs[0] == outputs[1]
    assert outputs[0]["kind"] == "rejected"


def test_evalspec_pickle_roundtrips_nested_runtime_overrides_and_chemistry_kernel() -> None:
    spec = EvalSpec(
        recipe_id="recipe-id",
        feedstock_recipe_digest="feedstock-recipe-digest",
        feedstock_id="lunar_mare_low_ti",
        profile_id="profile-id",
        fidelity="fast",
        code_version="pool-test-code",
        data_digests=_DATA_DIGESTS,
        additives_kg={"flux": {"Na2CO3": 1.25}},
        runtime_campaign_overrides={
            "C0": {"setpoints": {"temperature_C": 1650, "hold": {"hours": 2}}}
        },
        chemistry_kernel={
            "provider": {"name": "builtin", "options": {"strict": True}},
            "intents": ["vapor_pressure", {"name": "mre"}],
        },
    )

    restored = pickle.loads(pickle.dumps(spec))

    assert canonical_evalspec_json(restored) == canonical_evalspec_json(spec)


def test_pool_task_thaws_nested_mappingproxy_profile_for_pickle_boundary(
    tmp_path: Path,
) -> None:
    profile = MappingProxyType(
        {
            **_profile(),
            "objectives": (
                MappingProxyType(
                    {
                        "type": "composition_target",
                        "target": MappingProxyType(
                            {
                                "species_vector": MappingProxyType(
                                    {"Na": "retain", "K": "retain"}
                                )
                            }
                        ),
                    }
                ),
            ),
        }
    )

    task = pool_module._task_from_request(
        0,
        PoolEvaluationRequest(
            _patch(12),
            "lunar_mare_low_ti",
            "fast",
            candidate_id="proxy-profile",
        ),
        profile=profile,
        output_root=tmp_path,
    )

    assert not _contains_mappingproxy(task.profile)
    pickle.dumps(task)


def test_process_pool_thaws_nested_mappingproxy_profile(
    tmp_path: Path,
) -> None:
    profile = MappingProxyType(
        {
            **_profile(),
            "objectives": (
                MappingProxyType(
                    {
                        "type": "composition_target",
                        "target": MappingProxyType(
                            {
                                "species_vector": MappingProxyType(
                                    {"Na": "retain", "K": "retain"}
                                )
                            }
                        ),
                    }
                ),
            ),
        }
    )

    results = evaluate_batch(
        [
            PoolEvaluationRequest(
                _patch(13),
                "lunar_mare_low_ti",
                "fast",
                candidate_id="proxy-profile",
            )
        ],
        profile=profile,
        max_workers=2,
        output_root=tmp_path / "pool",
        evaluate_fn=_mappingproxy_profile_evaluate,
    )

    assert [result.candidate_id for result in results] == ["proxy-profile"]


def test_pool_empty_batch_policy(tmp_path: Path) -> None:
    class SpyStore:
        def __init__(self) -> None:
            self.initialized = False

        def initialize(self) -> None:
            self.initialized = True

    store = SpyStore()

    assert evaluate_batch([], output_root=tmp_path, results_store=store) == ()
    assert store.initialized is False
    assert list(tmp_path.iterdir()) == []


def test_pool_single_item_matches_serial_full_view(tmp_path: Path) -> None:
    request = PoolEvaluationRequest(
        _patch(11),
        "lunar_mare_low_ti",
        "fast",
        candidate_id="single",
    )
    pin_worker_env()
    serial = _fake_evaluate(
        request.patch,
        request.feedstock_id,
        request.fidelity,
        profile=_profile(),
        candidate_id=request.candidate_id,
        output_dir=str(tmp_path / "serial"),
    )

    pooled = evaluate_batch(
        [request],
        profile=_profile(),
        max_workers=1,
        output_root=tmp_path / "pool",
        evaluate_fn=_fake_evaluate,
    )[0]

    assert deterministic_result_view(pooled) == deterministic_result_view(serial)


def test_pool_unavailable_constructor_falls_back_to_serial(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    def unavailable_executor(*, max_workers: int | None, initializer: object) -> object:
        raise PermissionError("sandbox denies process spawn")

    monkeypatch.setattr(pool_module, "ProcessPoolExecutor", unavailable_executor)
    caplog.set_level("WARNING", logger="simulator.optimize.pool")
    for name in THREAD_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(pool_module._WORKER_OUTPUT_ENV, raising=False)

    result = evaluate_batch(
        [PoolEvaluationRequest(_patch(15), "lunar_mare_low_ti", "fast", candidate_id="a")],
        profile=_profile(),
        max_workers=2,
        output_root=tmp_path / "pool",
        evaluate_fn=_fake_evaluate,
    )[0]

    assert result.candidate_id == "a"
    assert result.objectives is not None
    assert result.objectives.values[0].value == 15.0
    assert result.run_reference is not None
    assert result.run_reference.trace["thread_env"] == {
        name: "1" for name in THREAD_ENV_VARS
    }
    assert (tmp_path / "pool" / "eval-000000" / "artifact.txt").exists()
    assert all(os.environ.get(name) is None for name in THREAD_ENV_VARS)
    assert os.environ.get(pool_module._WORKER_OUTPUT_ENV) is None
    assert "falling back to serial optimizer evaluation" in caplog.text


def test_pool_unavailable_submit_falls_back_to_serial(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class SubmitDeniedExecutor:
        def __init__(self, *, max_workers: int | None, initializer: object) -> None:
            self.max_workers = max_workers
            self.initializer = initializer
            self.shutdown_calls: list[dict[str, object]] = []

        def submit(self, fn: object, task: object, evaluate_fn: object) -> Future[object]:
            raise PermissionError("sandbox denies process semlock")

        def shutdown(self, *, wait: bool, cancel_futures: bool) -> None:
            self.shutdown_calls.append({"wait": wait, "cancel_futures": cancel_futures})

    executor = SubmitDeniedExecutor(max_workers=2, initializer=None)

    def executor_factory(*, max_workers: int | None, initializer: object) -> SubmitDeniedExecutor:
        assert max_workers == 2
        return executor

    monkeypatch.setattr(pool_module, "ProcessPoolExecutor", executor_factory)

    results = evaluate_batch(
        [
            PoolEvaluationRequest(_patch(16), "lunar_mare_low_ti", "fast", candidate_id="a"),
            PoolEvaluationRequest(_patch(17), "lunar_mare_low_ti", "fast", candidate_id="b"),
        ],
        profile=_profile(),
        max_workers=2,
        output_root=tmp_path / "pool",
        evaluate_fn=_fake_evaluate,
    )

    assert [result.candidate_id for result in results] == ["a", "b"]
    assert executor.shutdown_calls == [{"wait": False, "cancel_futures": True}]


def test_pool_uses_isolated_output_dirs_without_chdir(tmp_path: Path) -> None:
    cwd = os.getcwd()
    requests = [
        PoolEvaluationRequest(_patch(3), "lunar_mare_low_ti", "fast", candidate_id="a"),
        PoolEvaluationRequest(_patch(4), "lunar_mare_low_ti", "fast", candidate_id="b"),
    ]

    results = evaluate_batch(
        requests,
        profile=_profile(),
        max_workers=2,
        output_root=tmp_path,
        evaluate_fn=_fake_evaluate,
    )

    assert os.getcwd() == cwd
    output_dirs = {
        Path(result.run_reference.trace["output_dir"])
        for result in results
        if result.run_reference is not None
    }
    assert output_dirs == {tmp_path / "eval-000000", tmp_path / "eval-000001"}
    assert all((path / "artifact.txt").exists() for path in output_dirs)
    assert {
        result.run_reference.trace["cwd"]
        for result in results
        if result.run_reference is not None
    } == {cwd}


def test_pin_worker_env_runs_in_workers(tmp_path: Path) -> None:
    result = evaluate_batch(
        [PoolEvaluationRequest(_patch(5), "lunar_mare_low_ti", "fast", candidate_id="a")],
        profile=_profile(),
        max_workers=1,
        output_root=tmp_path,
        evaluate_fn=_fake_evaluate,
    )[0]

    assert result.run_reference is not None
    assert result.run_reference.trace["thread_env"] == {name: "1" for name in THREAD_ENV_VARS}


def test_engine_bug_abort_propagates_from_worker(tmp_path: Path) -> None:
    with pytest.raises(EngineBugAbort, match="worker engine bug"):
        evaluate_batch(
            [PoolEvaluationRequest(_patch(6), "lunar_mare_low_ti", "fast", candidate_id="bad")],
            profile=_profile(),
            max_workers=1,
            output_root=tmp_path,
            evaluate_fn=_engine_bug_evaluate,
        )


def test_worker_abort_survives_teardown_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class BrokenShutdownExecutor:
        def __init__(self, *, max_workers: int | None, initializer: object) -> None:
            self.max_workers = max_workers
            self.initializer = initializer
            self.future: Future[object] | None = None

        def submit(self, fn: object, task: object, evaluate_fn: object) -> Future[object]:
            future: Future[object] = Future()
            future.set_result(
                {
                    "kind": "abort",
                    "index": 0,
                    "abort": {
                        "message": "original worker bug",
                        "category": FailureCategory.ENGINE_BUG,
                        "patch": _patch(6),
                        "candidate_id": "bad",
                        "eval_spec": None,
                        "cache_key": None,
                    },
                }
            )
            self.future = future
            return future

        def shutdown(self, *, wait: bool, cancel_futures: bool) -> None:
            raise RuntimeError("teardown boom")

    executor = BrokenShutdownExecutor(max_workers=1, initializer=None)

    def executor_factory(
        *, max_workers: int | None, initializer: object
    ) -> BrokenShutdownExecutor:
        return executor

    def fake_wait(
        futures: object, *, return_when: object, timeout: object = None
    ) -> tuple[set[Future[object]], set[Future[object]]]:
        del timeout
        return set(futures), set()

    monkeypatch.setattr(pool_module, "ProcessPoolExecutor", executor_factory)
    monkeypatch.setattr(pool_module, "wait", fake_wait)

    with pytest.raises(EngineBugAbort, match="original worker bug") as exc_info:
        evaluate_batch(
            [PoolEvaluationRequest(_patch(6), "lunar_mare_low_ti", "fast", candidate_id="bad")],
            profile=_profile(),
            max_workers=1,
            output_root=tmp_path,
            evaluate_fn=_fake_evaluate,
        )

    assert type(exc_info.value) is EngineBugAbort
    assert any("teardown boom" in note for note in exc_info.value.__notes__)


def test_parent_process_is_single_result_store_writer(tmp_path: Path) -> None:
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version="pool-test-code",
        current_data_digests=_DATA_DIGESTS,
    )
    requests = [
        PoolEvaluationRequest(_patch(7), "lunar_mare_low_ti", "fast", candidate_id="a"),
        PoolEvaluationRequest(_patch(8), "lunar_mare_low_ti", "fast", candidate_id="b"),
    ]

    results = evaluate_batch(
        requests,
        profile=_profile(),
        max_workers=2,
        output_root=tmp_path / "pool",
        results_store=store,
        evaluate_fn=_fake_evaluate,
        created_at="2026-05-31T00:00:00+00:00",
    )

    persisted = [store.lookup(result.eval_spec) for result in results]
    assert [result is not None for result in persisted] == [True, True]
    assert {
        result.candidate_id: deterministic_result_view(result)
        for result in persisted
        if result is not None
    } == {result.candidate_id: deterministic_result_view(result) for result in results}


def test_pool_store_rejection_warns_and_continues(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version="pool-test-code",
        current_data_digests=_DATA_DIGESTS,
    )
    requests = [
        PoolEvaluationRequest(_patch(13), "lunar_mare_low_ti", "fast", candidate_id="reject"),
        PoolEvaluationRequest(_patch(14), "lunar_mare_low_ti", "fast", candidate_id="store"),
    ]
    caplog.set_level("WARNING", logger="simulator.optimize.pool")

    results = evaluate_batch(
        requests,
        profile=_profile(),
        max_workers=2,
        output_root=tmp_path / "pool",
        results_store=store,
        evaluate_fn=_store_rejected_evaluate,
        created_at="2026-05-31T00:00:00+00:00",
    )

    assert [result.candidate_id for result in results] == ["reject", "store"]
    assert store.lookup(results[0].eval_spec) is None
    assert store.lookup(results[1].eval_spec) is not None
    assert "result_store_write_rejected" in caplog.text
    assert "out_of_domain_provenance" in caplog.text


def test_pool_duplicate_cache_key_policy(tmp_path: Path) -> None:
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version="pool-test-code",
        current_data_digests=_DATA_DIGESTS,
    )
    requests = [
        PoolEvaluationRequest(_patch(12), "lunar_mare_low_ti", "fast", candidate_id="first"),
        PoolEvaluationRequest(_patch(12), "lunar_mare_low_ti", "fast", candidate_id="second"),
    ]

    results = evaluate_batch(
        requests,
        profile=_profile(),
        max_workers=2,
        output_root=tmp_path / "pool",
        results_store=store,
        evaluate_fn=_fake_evaluate,
        created_at="2026-05-31T00:00:00+00:00",
    )

    assert [result.candidate_id for result in results] == ["first", "second"]
    assert (tmp_path / "pool" / "eval-000000" / "artifact.txt").exists()
    assert (tmp_path / "pool" / "eval-000001" / "artifact.txt").exists()
    persisted = store.lookup(results[0].eval_spec)
    assert persisted is not None
    assert persisted.candidate_id == "second"


@pytest.mark.serial  # red under -n auto trains 11-12, green -n0 serial rerun 2026-08-02, timeout/subprocess-timing class
@pytest.mark.xdist_group("serial")
def test_pool_mixed_feasible_infeasible_abort_no_partial_store_no_hang(
    spawnable_process_pool: None,
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "results.sqlite"
    store = ResultStore(
        store_path,
        current_code_version="pool-test-code",
        current_data_digests=_DATA_DIGESTS,
    )
    requests = [
        PoolEvaluationRequest(_patch(50), "lunar_mare_low_ti", "fast", candidate_id="slow"),
        PoolEvaluationRequest(_patch(-1), "lunar_mare_low_ti", "fast", candidate_id="infeasible"),
        PoolEvaluationRequest(_patch(99), "lunar_mare_low_ti", "fast", candidate_id="abort"),
    ]

    started = time.monotonic()
    with pytest.raises(EngineBugAbort, match="abort for candidate abort"):
        evaluate_batch(
            requests,
            profile=_profile(),
            max_workers=2,
            output_root=tmp_path / "pool",
            results_store=store,
            evaluate_fn=_slow_or_abort_evaluate,
        )

    elapsed = time.monotonic() - started
    # Pre-e65dea7c, _abort_executor was process.terminate() +
    # shutdown(wait=False). That returned in well under 2s while
    # descendants could leak — the old pin encoded that unsafe skip.
    # Current teardown SIGSTOPs, snapshots descendants for
    # _DESCENDANT_SNAPSHOT_SECONDS (0.25s, polled until the deadline),
    # SIGKILLs, then joins up to _WORKER_TERMINATE_GRACE_SECONDS (5.0s)
    # per in-flight worker. That wait is the required reap, not slack.
    # The 20s sleeper on candidate "slow" is the sentinel: if abort
    # failed to preempt, this test would wait the full sleep. Bound
    # abort-to-return strictly below that sentinel. Also prove the
    # sleeper did not finish (no artifact) and nothing was stored.
    assert elapsed < 20.0
    assert not (tmp_path / "pool" / "eval-000000" / "artifact.txt").exists()
    with sqlite3.connect(store_path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM results").fetchone()[0]
    assert count == 0


@pytest.mark.skipif(os.name != "posix", reason="os._exit crash sentinel is POSIX-only")
def test_pool_worker_hard_crash_reports_candidate(
    spawnable_process_pool: None,
    tmp_path: Path,
) -> None:
    with pytest.raises(RuntimeError, match="candidate_id='crashy' index=0"):
        evaluate_batch(
            [
                PoolEvaluationRequest(
                    _patch(13),
                    "lunar_mare_low_ti",
                    "fast",
                    candidate_id="crashy",
                )
            ],
            profile=_profile(),
            max_workers=1,
            output_root=tmp_path,
            evaluate_fn=_hard_crash_evaluate,
        )


def test_pool_nonpicklable_request_payload_preflight(tmp_path: Path) -> None:
    with pytest.raises(
        TypeError,
        match=r"candidate_id='bad-payload' index=0 profile\['bad'\]",
    ):
        evaluate_batch(
            [
                PoolEvaluationRequest(
                    _patch(14),
                    "lunar_mare_low_ti",
                    "fast",
                    profile={"bad": lambda value: value},
                    candidate_id="bad-payload",
                )
            ],
            max_workers=1,
            output_root=tmp_path,
            evaluate_fn=_fake_evaluate,
        )


def test_supervised_process_context_refuses_unpicklable_task() -> None:
    task = replace(
        _pool_task(
            0,
            feedstock_id="lunar_mare_low_ti",
            stage0_subprocess_required=False,
        ),
        profile={"bad": lambda value: value},
    )

    with pytest.raises(TypeError, match="must be picklable"):
        pool_module._supervised_process_context(
            task,
            _fake_evaluate,
            None,
        )


def test_pool_large_batch_bounded_inflight(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    popen_type = subprocess.Popen
    assert isinstance(popen_type, type)

    class FakeExecutor:
        def __init__(self, *, max_workers: int | None, initializer: object) -> None:
            self.max_workers = max_workers
            self.initializer = initializer
            self.active = 0
            self.max_active = 0
            self.shutdown_calls: list[dict[str, object]] = []

        def submit(self, fn: object, task: object, evaluate_fn: object) -> Future[object]:
            future: Future[object] = Future()
            future._pool_task = task
            future._evaluate_fn = evaluate_fn
            future._owner = self
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            return future

        def shutdown(self, *, wait: bool, cancel_futures: bool) -> None:
            self.shutdown_calls.append({"wait": wait, "cancel_futures": cancel_futures})

    fake_executor = FakeExecutor(max_workers=2, initializer=None)

    def executor_factory(*, max_workers: int | None, initializer: object) -> FakeExecutor:
        assert max_workers == 2
        return fake_executor

    def fake_wait(
        futures: object, *, return_when: object, timeout: object = None
    ) -> tuple[set[Future[object]], set[Future[object]]]:
        del timeout
        future = next(iter(futures))
        owner = future._owner
        if not future.done():
            outcome = pool_module._evaluate_pool_task(future._pool_task, future._evaluate_fn)
            future.set_result(outcome)
            owner.active -= 1
        return {future}, set(futures) - {future}

    monkeypatch.setattr(pool_module, "ProcessPoolExecutor", executor_factory)
    monkeypatch.setattr(pool_module, "wait", fake_wait)
    requests = [
        PoolEvaluationRequest(_patch(value), "lunar_mare_low_ti", "fast", candidate_id=f"c{value}")
        for value in range(20)
    ]

    results = evaluate_batch(
        requests,
        profile=_profile(),
        max_workers=2,
        output_root=tmp_path,
        evaluate_fn=_fake_evaluate,
    )

    assert len(results) == len(requests)
    assert fake_executor.max_active <= 4
    assert subprocess.Popen is popen_type


def test_cross_process_float_drift_sentinel_serial_vs_pool(tmp_path: Path) -> None:
    profile = _profile()
    requests = [
        PoolEvaluationRequest(_patch(21), "lunar_mare_low_ti", "fast", candidate_id="a"),
        PoolEvaluationRequest(_patch(22), "lunar_mare_low_ti", "fast", candidate_id="b"),
    ]
    serial_views = [
        deterministic_result_view(
            _float_reduction_evaluate(
                request.patch,
                request.feedstock_id,
                request.fidelity,
                profile=profile,
                candidate_id=request.candidate_id,
                output_dir=str(tmp_path / "serial" / str(request.candidate_id)),
            )
        )
        for request in requests
    ]

    for repeat in range(2):
        pooled = evaluate_batch(
            requests,
            profile=profile,
            max_workers=2,
            output_root=tmp_path / f"pool-{repeat}",
            evaluate_fn=_float_reduction_evaluate,
        )
        assert [deterministic_result_view(result) for result in pooled] == serial_views
