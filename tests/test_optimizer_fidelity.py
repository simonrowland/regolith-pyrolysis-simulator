from __future__ import annotations

from dataclasses import replace
import inspect
import json
import math
import multiprocessing
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import simulator.backends as backend_module
import simulator.optimize.fidelity as fidelity_module
import simulator.optimize.pool as pool_module
import simulator.optimize.worker_runtime as worker_runtime_module
from simulator.optimize.doe import (
    DEPENDENCY_FREE_LHC_SAMPLER,
    DoeSpec,
    FidelityCorrelationResult,
)
from simulator.optimize.evaluate import EvaluationAbort, FailureCategory, RunReference, ScoredResult
from simulator.optimize.evalspec import EvalSpec
from simulator.optimize.fidelity import DEFAULT_THRESHOLD_PROFILE, run_fidelity_correlation
from simulator.optimize.objective import (
    ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC,
    ObjectiveValue,
    ObjectiveVector,
)
from simulator.supervised_process_pool import DEFAULT_PROCESS_TASK_TIMEOUT_SECONDS
from simulator.optimize.recipe import KnobSpec, RecipePatch, RecipeSchema
from simulator.optimize.worker_runtime import WARM_WORKERS_ENV

FEEDSTOCK_ID = "lunar_mare_low_ti"


def _schema() -> RecipeSchema:
    return RecipeSchema(
        allowlist=(
            KnobSpec(
                path=("campaigns", "C0", "temp_range_C"),
                kind="float",
                low=20,
                high=950,
            ),
        )
    )


def _doe(n_samples: int = 8) -> DoeSpec:
    return DoeSpec(
        schema=_schema(),
        n_samples=n_samples,
        seed=42,
        sampler_name=DEPENDENCY_FREE_LHC_SAMPLER,
    )


@pytest.mark.parametrize("timeout_s", [math.nan, math.inf, -math.inf, 0.0, -1.0])
def test_fidelity_timeout_refuses_non_finite_or_non_positive_values(
    timeout_s: float,
) -> None:
    with pytest.raises(ValueError, match="finite and positive"):
        run_fidelity_correlation(
            _doe(1),
            _perfect_fast,
            _perfect_high,
            feedstock_id=FEEDSTOCK_ID,
            per_eval_timeout_s=timeout_s,
        )


def _install_delayed_fidelity_results(
    monkeypatch: pytest.MonkeyPatch,
    *,
    worker_elapsed_s: float,
    parent_wake_s: float,
    release_done_on_join: bool = False,
) -> None:
    class _Queue:
        def __init__(self, *, result_queue: bool) -> None:
            self.items: list[dict[str, object]] = []
            self.held_done: list[dict[str, object]] = []
            self.is_result_queue = result_queue
            self.peer: _Queue | None = None
            self.total_started = 0
            self.started_seen = 0
            self.last_message_kind: str | None = None
            self.released = False

        def cancel_join_thread(self) -> None:
            pass

        def put(self, value: object) -> None:
            if self.is_result_queue or not isinstance(value, fidelity_module._FidelityTask):
                return
            assert self.peer is not None
            payload = fidelity_module._evaluate_fidelity_task(value)
            self.peer.total_started += 1
            self.peer.items.append(
                {"kind": "started", "tier": value.tier, "index": value.index}
            )
            self.peer.held_done.append(
                {
                    "kind": "done",
                    "tier": value.tier,
                    "index": value.index,
                    "elapsed_s": worker_elapsed_s,
                    "payload": payload,
                }
            )

        def _pop(self) -> dict[str, object]:
            if not self.items:
                self.last_message_kind = None
                raise fidelity_module.Empty
            message = self.items.pop(0)
            self.last_message_kind = str(message["kind"])
            if self.last_message_kind == "started":
                self.started_seen += 1
            return message

        def get(self, timeout: float | None = None) -> dict[str, object]:
            del timeout
            return self._pop()

        def get_nowait(self) -> dict[str, object]:
            return self._pop()

        def release_held_done(self) -> None:
            self.items.extend(self.held_done)
            self.held_done.clear()
            self.released = True

        def close(self) -> None:
            pass

    class _Worker:
        def __init__(self, result_queue: _Queue) -> None:
            self.alive = True
            self.result_queue = result_queue

        def start(self) -> None:
            pass

        def is_alive(self) -> bool:
            return self.alive

        def terminate(self) -> None:
            self.alive = False

        def join(self, timeout: float | None = None) -> None:
            del timeout
            if release_done_on_join:
                self.result_queue.release_held_done()
            self.alive = False

    class _Context:
        def __init__(self) -> None:
            self.queue_count = 0
            self.task_queue: _Queue | None = None
            self.result_queue: _Queue | None = None

        def Queue(self) -> _Queue:
            self.queue_count += 1
            if self.queue_count % 2:
                self.task_queue = _Queue(result_queue=False)
                return self.task_queue
            self.result_queue = _Queue(result_queue=True)
            assert self.task_queue is not None
            self.task_queue.peer = self.result_queue
            return self.result_queue

        def Process(self, **kwargs: object) -> _Worker:
            del kwargs
            assert self.result_queue is not None
            return _Worker(self.result_queue)

    context = _Context()
    actual_mp = fidelity_module.mp
    monkeypatch.setattr(
        fidelity_module,
        "mp",
        SimpleNamespace(
            get_all_start_methods=actual_mp.get_all_start_methods,
            get_context=lambda _method: context,
        ),
    )

    def parent_clock() -> float:
        result_queue = context.result_queue
        if result_queue is None:
            return 0.0
        if (
            result_queue.last_message_kind != "started"
            and result_queue.total_started > 0
            and result_queue.started_seen == result_queue.total_started
            and result_queue.held_done
        ):
            if release_done_on_join:
                return parent_wake_s
            result_queue.items.extend(result_queue.held_done)
            result_queue.held_done.clear()
            result_queue.released = True
            return parent_wake_s
        return parent_wake_s if result_queue.released else 0.0

    monkeypatch.setattr(
        fidelity_module,
        "time",
        SimpleNamespace(monotonic=parent_clock),
    )


def _run_fidelity_timeout_victims(tmp_path: Path) -> tuple[str, str, tuple[str, ...]]:
    cached_real = run_fidelity_correlation(
        _doe(),
        _authoritative_cached_real_fast,
        _authoritative_mixed_perfect_high,
        top_k=(3,),
        per_eval_timeout_s=1.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={
            "fidelities": {
                "fast": {"backend_name": "cached-real"},
                "high": {"backend_name": "alphamelts"},
            }
        },
        objective_names=("oxygen_kg", "energy_kWh"),
        artifact_dir=tmp_path / "cached-real",
    )
    cached_payload = json.loads(Path(cached_real.artifact_paths["json"]).read_text())
    missing_objective = run_fidelity_correlation(
        _doe(),
        _perfect_fast,
        _authoritative_high_missing_energy_objective,
        top_k=(3,),
        per_eval_timeout_s=1.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={
            "fidelities": {
                "fast": {"backend_name": "internal-analytical"},
                "high": {"backend_name": "alphamelts"},
            }
        },
        objective_names=("oxygen_kg", "energy_kWh"),
        artifact_dir=tmp_path / "missing-objective",
    )
    return (
        str(cached_payload["backend_arms"]["fast"]["backend_status"]),
        missing_objective.confidence,
        missing_objective.notes,
    )


def test_fidelity_victims_keep_on_time_results_when_parent_wakes_late(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(WARM_WORKERS_ENV, "0")
    _install_delayed_fidelity_results(
        monkeypatch,
        worker_elapsed_s=0.5,
        parent_wake_s=2.0,
    )

    cached_status, confidence, notes = _run_fidelity_timeout_victims(tmp_path)

    assert cached_status == "ok"
    assert confidence == "inconclusive"
    assert any(
        f"declared objective '{ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC}' missing in high arm"
        in note
        for note in notes
    )


def test_fidelity_victims_report_exact_values_for_late_worker_results(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(WARM_WORKERS_ENV, "0")
    _install_delayed_fidelity_results(
        monkeypatch,
        worker_elapsed_s=1.5,
        parent_wake_s=0.5,
    )

    cached_status, confidence, _notes = _run_fidelity_timeout_victims(tmp_path)

    assert cached_status == "not_run"
    assert confidence == "low"


def test_fidelity_victims_keep_on_time_results_unread_until_worker_join(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(WARM_WORKERS_ENV, "0")
    _install_delayed_fidelity_results(
        monkeypatch,
        worker_elapsed_s=0.5,
        parent_wake_s=2.0,
        release_done_on_join=True,
    )

    cached_status, confidence, notes = _run_fidelity_timeout_victims(tmp_path)

    assert cached_status == "ok"
    assert confidence == "inconclusive"
    assert any(
        f"declared objective '{ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC}' missing in high arm"
        in note
        for note in notes
    )


def test_fidelity_timeout_drains_large_multiprocessing_result_before_join_watchdog() -> None:
    script = textwrap.dedent(
        """
        import time

        import simulator.optimize.fidelity as fidelity
        from simulator.optimize.fidelity import _FidelityTask, _drop, _run_eval_batch
        from simulator.optimize.recipe import RecipePatch

        def large_drop(task):
            time.sleep(0.1)
            return {
                "kind": "drop",
                "drop": _drop(task.index, task.tier, task.candidate_id, "error", "test"),
                "large_payload": b"x" * (2 * 1024 * 1024),
            }

        fidelity._evaluate_fidelity_task = large_drop
        fidelity._start_method = lambda: "fork"
        task = _FidelityTask(
            index=0,
            tier="high",
            fn=eval,
            patch=RecipePatch({}),
            feedstock_id="test-feedstock",
            fidelity="high",
            profile={},
            candidate_id="large-queue-payload",
            kwargs={},
        )
        outcome = _run_eval_batch([task], timeout_s=0.02, max_workers=1)
        assert outcome[("high", 0)][1]["reason"] == "timeout"
        print("large multiprocessing result drained")
        """
    )
    env = {
        **os.environ,
        WARM_WORKERS_ENV: "0",
    }
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=60.0)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        pytest.fail("fidelity result queue join/drain exceeded the 60-second watchdog")

    assert process.returncode == 0, stderr
    assert "large multiprocessing result drained" in stdout


def test_fidelity_worker_stamps_elapsed_time_on_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(WARM_WORKERS_ENV, "0")
    task = _warm_task()

    class _InputQueue:
        def __init__(self) -> None:
            self.items = [task, None]

        def get(self) -> object:
            return self.items.pop(0)

    class _OutputQueue:
        def __init__(self) -> None:
            self.items: list[dict[str, object]] = []

        def put(self, value: dict[str, object]) -> None:
            self.items.append(value)

    monkeypatch.setattr(fidelity_module, "_initialize_fidelity_worker", lambda _spec: None)
    clock_values = iter((4.0, 4.25))
    monkeypatch.setattr(
        fidelity_module,
        "time",
        SimpleNamespace(monotonic=lambda: next(clock_values)),
    )
    result_queue = _OutputQueue()

    fidelity_module._fidelity_worker_loop(_InputQueue(), result_queue, None)

    assert [message["kind"] for message in result_queue.items] == ["started", "done"]
    assert result_queue.items[1]["elapsed_s"] == pytest.approx(0.25)

    def stalled(warm_runtime):
        raise fidelity_module._EngineSlotUnavailable("startup")

    monkeypatch.setattr(fidelity_module, "_initialize_fidelity_worker", stalled)
    result_queue = _OutputQueue()
    fidelity_module._fidelity_worker_loop(_InputQueue(), result_queue, None)
    assert result_queue.items == [{"kind": "slot_abort", "worker_name": "startup"}]


def test_fidelity_skips_stage0_route_lookup_when_warm_workers_are_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(WARM_WORKERS_ENV, "0")
    task = _warm_task()

    def unexpected_route_lookup(_task: fidelity_module._FidelityTask) -> bool:
        pytest.fail("disabled warm workers do not need a stage-0 route lookup")

    monkeypatch.setattr(
        fidelity_module,
        "_task_stage0_subprocess_required",
        unexpected_route_lookup,
    )

    result = fidelity_module._call_evaluate_fn(task)

    assert result.candidate_id == task.candidate_id


def test_t155_fidelity_tasks_propagate_conditional_context_to_both_arms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, list[object]] = {"fast": [], "high": []}

    def fake_run_eval_batch(tasks, timeout_s, *, max_workers):
        del timeout_s, max_workers
        outcomes = {}
        for task in tasks:
            captured[task.tier].append(task.kwargs["conditional_context"])
            outcomes[(task.tier, task.index)] = (
                _result(
                    task.candidate_id,
                    oxygen_kg=float(task.index + 1),
                    energy_kwh=float(task.index + 2),
                    backend_name="internal-analytical",
                    backend_status="ok",
                ),
                None,
            )
        return outcomes

    monkeypatch.setattr(fidelity_module, "_run_eval_batch", fake_run_eval_batch)
    run_fidelity_correlation(
        DoeSpec(
            schema=RecipeSchema(),
            n_samples=2,
            seed=42,
            sampler_name=DEPENDENCY_FREE_LHC_SAMPLER,
        ),
        _perfect_fast,
        _perfect_high,
        feedstock_id=FEEDSTOCK_ID,
        per_eval_timeout_s=1.0,
    )

    assert captured["fast"] == captured["high"]
    assert [dict(context.conditional_mask)["mre-cap-v1"] for context in captured["fast"]] == [
        "inactive",
        "active",
    ]
    assert all(context.conditional_subspace_digest for context in captured["fast"])


def _index(candidate_id: str | None) -> int:
    assert candidate_id is not None
    return int(candidate_id.split("-")[-2])


def _candidate_fidelity(candidate_id: str | None) -> str:
    return str(candidate_id).rsplit("-", 1)[-1] if candidate_id else "test"


def _eval_spec(candidate_id: str | None, backend_name: str) -> EvalSpec:
    return EvalSpec(
        recipe_id=f"recipe-{candidate_id or 'test'}",
        feedstock_recipe_digest="feedstock-digest",
        feedstock_id=FEEDSTOCK_ID,
        profile_id="test-profile",
        fidelity=_candidate_fidelity(candidate_id),
        code_version="test",
        data_digests={
            "feedstocks": "feedstocks-digest",
            "foulant_thermo": "foulant-thermo-digest",
            "materials": "materials-digest",
            "profile": "profile-digest",
            "setpoints": "setpoints-digest",
            "species_catalog": "species-catalog-digest",
            "vapor_pressures": "vapor-pressures-digest",
        },
        backend_name=backend_name,
    )


def _run_reference(
    backend_status: str | None,
    backend_name: str | None = None,
) -> RunReference | None:
    if backend_status is None:
        return None
    trace: dict[str, object] = {"backend_status": backend_status}
    product_summary: dict[str, object] = {}
    if backend_name is not None:
        trace.update(
            {
                "backend_authoritative": backend_status == "ok",
            }
        )
        product_summary["backend_name"] = backend_name
    evidence_class = None
    if backend_name is not None and backend_name != "cached-real":
        evidence_class = {
            "alphamelts": "melts",
            "internal-analytical": "internal-analytical",
        }.get(backend_name, backend_name)
    return RunReference(
        status="ok",
        trace=trace,
        product_summary=product_summary,
        backend_status=backend_status,
        backend_authoritative=(backend_status == "ok" if backend_name else None),
        evidence_class=evidence_class,
    )


def _result(
    candidate_id: str | None,
    *,
    oxygen_kg: float,
    energy_kwh: float,
    feasible: bool = True,
    backend_name: str | None = None,
    backend_status: str | None = None,
) -> ScoredResult:
    eval_spec = _eval_spec(candidate_id, backend_name or "internal-analytical")
    cache_key = f"cache-{candidate_id}"
    run_reference = _run_reference(backend_status, backend_name)
    if not feasible:
        return ScoredResult(
            candidate_id=candidate_id,
            eval_spec=eval_spec,
            cache_key=cache_key,
            feasible=False,
            failure_category=FailureCategory.INFEASIBLE_RECIPE,
            run_reference=run_reference,
        )
    return ScoredResult(
        candidate_id=candidate_id,
        eval_spec=eval_spec,
        cache_key=cache_key,
        feasible=True,
        objectives=ObjectiveVector(
            (
                ObjectiveValue("oxygen_kg", "maximize", oxygen_kg, "kg", 0),
                ObjectiveValue("energy_kWh", "minimize", energy_kwh, "kWh", 1),
            )
        ),
        run_reference=run_reference,
    )


def _warm_task(*, feedstock_id: str = FEEDSTOCK_ID) -> fidelity_module._FidelityTask:
    return fidelity_module._FidelityTask(
        index=0,
        tier="high",
        fn=_perfect_high,
        patch=RecipePatch({}),
        feedstock_id=feedstock_id,
        fidelity="high",
        profile={
            "run": {"backend_name": "alphamelts"},
            "fidelities": {"high": {"backend_name": "alphamelts"}},
        },
        candidate_id="fidelity-doe-000000-high",
        kwargs={},
    )


def test_fidelity_warm_runtime_spec_carries_feedstock_subprocess_route() -> None:
    spec = fidelity_module._warm_runtime_spec((_warm_task(),))

    assert spec == fidelity_module._FidelityWarmRuntimeSpec(
        backend_name="alphamelts",
        feedstock_id=FEEDSTOCK_ID,
        stage0_subprocess_required=True,
    )


def test_fidelity_warm_runtime_spec_keeps_benign_feedstock_inprocess() -> None:
    feedstock_id = "m_type_metallic_phase"
    spec = fidelity_module._warm_runtime_spec(
        (_warm_task(feedstock_id=feedstock_id),)
    )

    assert spec == fidelity_module._FidelityWarmRuntimeSpec(
        backend_name="alphamelts",
        feedstock_id=feedstock_id,
        stage0_subprocess_required=False,
    )


def test_fidelity_subprocess_routing_uses_shared_backend_predicate() -> None:
    fidelity_source = Path(fidelity_module.__file__).read_text()
    task_route_source = inspect.getsource(
        pool_module._task_stage0_subprocess_required
    )
    init_route_source = inspect.getsource(fidelity_module._initialize_fidelity_worker)

    assert (
        fidelity_module._task_stage0_subprocess_required
        is pool_module._task_stage0_subprocess_required
    )
    assert (
        pool_module.requires_stage0_subprocess
        is backend_module.requires_stage0_subprocess
    )
    assert "requires_stage0_subprocess" in task_route_source
    assert "_task_stage0_subprocess_required" in init_route_source
    assert "STAGE0_SUBPROCESS_FEEDSTOCK_IDS" not in fidelity_source
    assert "is_spinel_rich_stage0_subprocess_feedstock" not in fidelity_source


def test_fidelity_warm_worker_initialization_rechecks_feedstock_subprocess_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    feedstock_id = "ci_carbonaceous_chondrite"
    calls: list[dict[str, object]] = []
    backend = object()

    def fake_resolve_backend(
        backend_name: str,
        *_args: object,
        **kwargs: object,
    ) -> object:
        feedstocks = kwargs.get("feedstocks")
        calls.append(
            {
                "backend_name": backend_name,
                "feedstock_id": kwargs.get("feedstock_id"),
                "feedstock_present": feedstocks is not None
                and feedstock_id in feedstocks,
                "stage0_subprocess_required": kwargs.get(
                    "stage0_subprocess_required"
                ),
            }
        )
        return backend

    monkeypatch.delenv(WARM_WORKERS_ENV, raising=False)
    monkeypatch.setattr(worker_runtime_module, "resolve_backend", fake_resolve_backend)
    worker_runtime_module.clear_worker_runtime()
    try:
        fidelity_module._initialize_fidelity_worker(
            fidelity_module._FidelityWarmRuntimeSpec(
                backend_name="alphamelts",
                feedstock_id=feedstock_id,
                stage0_subprocess_required=False,
            )
        )

        assert calls == [
            {
                "backend_name": "alphamelts",
                "feedstock_id": feedstock_id,
                "feedstock_present": True,
                "stage0_subprocess_required": True,
            }
        ]
        assert (
            worker_runtime_module.get_worker_runtime(
                feedstock_id=feedstock_id,
                stage0_subprocess_required=True,
            )
            is not None
        )
        assert (
            worker_runtime_module.get_worker_runtime(
                feedstock_id=feedstock_id,
                stage0_subprocess_required=False,
            )
            is None
        )
    finally:
        worker_runtime_module.clear_worker_runtime()


def test_fidelity_task_requests_matching_feedstock_worker_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []
    runtime = object()

    def fake_get_worker_runtime(**kwargs: object) -> object:
        calls.append(dict(kwargs))
        return runtime

    def fake_eval(
        patch: RecipePatch,
        feedstock_id: str,
        fidelity: str,
        *,
        profile: dict[str, object],
        candidate_id: str | None = None,
        worker_runtime: object | None = None,
    ) -> ScoredResult:
        del patch, feedstock_id, fidelity, profile
        assert worker_runtime is runtime
        return _result(candidate_id, oxygen_kg=1.0, energy_kwh=2.0)

    task = _warm_task()
    task = fidelity_module._FidelityTask(
        **{**task.__dict__, "fn": fake_eval}
    )
    monkeypatch.setattr(worker_runtime_module, "get_worker_runtime", fake_get_worker_runtime)

    fidelity_module._call_evaluate_fn(task)

    assert calls == [
        {
            "feedstock_id": FEEDSTOCK_ID,
            "stage0_subprocess_required": True,
        }
    ]


def _perfect_fast(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
) -> ScoredResult:
    del patch, feedstock_id, fidelity, profile
    value = float(_index(candidate_id) // 2)
    return _result(candidate_id, oxygen_kg=value, energy_kwh=100.0 - value)


def _perfect_high(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
) -> ScoredResult:
    return _perfect_fast(
        patch,
        feedstock_id,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
    )


def _mixed_perfect_fast(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
) -> ScoredResult:
    del patch, feedstock_id, fidelity, profile
    index = _index(candidate_id)
    value = float(index // 2)
    return _result(candidate_id, oxygen_kg=value, energy_kwh=100.0 - value, feasible=index < 6)


def _mixed_perfect_high(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
) -> ScoredResult:
    return _mixed_perfect_fast(
        patch,
        feedstock_id,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
    )


def _authoritative_mixed_perfect_high(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
) -> ScoredResult:
    del patch, feedstock_id, fidelity, profile
    index = _index(candidate_id)
    value = float(index // 2)
    return _result(
        candidate_id,
        oxygen_kg=value,
        energy_kwh=100.0 - value,
        feasible=index < 6,
        backend_name="alphamelts",
        backend_status="ok",
    )


def _authoritative_cached_real_fast(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
) -> ScoredResult:
    del patch, feedstock_id, fidelity, profile
    index = _index(candidate_id)
    value = float(index // 2)
    return _result(
        candidate_id,
        oxygen_kg=value,
        energy_kwh=100.0 - value,
        feasible=index < 6,
        backend_name="cached-real",
        backend_status="ok",
    )


def _authoritative_high_missing_energy_objective(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
) -> ScoredResult:
    del patch, feedstock_id, fidelity, profile
    value = float(_index(candidate_id) // 2)
    eval_spec = _eval_spec(candidate_id, "alphamelts")
    return ScoredResult(
        candidate_id=candidate_id,
        eval_spec=eval_spec,
        cache_key=f"cache-{candidate_id}",
        feasible=True,
        objectives=ObjectiveVector(
            (
                ObjectiveValue("oxygen_kg", "maximize", value, "kg", 0),
            )
        ),
        run_reference=_run_reference("ok"),
    )


def _anti_high(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
) -> ScoredResult:
    del patch, feedstock_id, fidelity, profile
    value = float(_index(candidate_id) // 2)
    return _result(candidate_id, oxygen_kg=-value, energy_kwh=100.0 + value)


def _all_infeasible(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
) -> ScoredResult:
    del patch, feedstock_id, fidelity, profile
    return _result(candidate_id, oxygen_kg=0.0, energy_kwh=0.0, feasible=False)


def _constant_mixed(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
) -> ScoredResult:
    del patch, feedstock_id, fidelity, profile
    return _result(
        candidate_id,
        oxygen_kg=1.0,
        energy_kwh=100.0,
        feasible=_index(candidate_id) < 6,
    )


def _always_error(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
) -> ScoredResult:
    del patch, feedstock_id, fidelity, profile, candidate_id
    raise RuntimeError("synthetic evaluator failure")


def _engine_abort(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
) -> ScoredResult:
    del feedstock_id, fidelity, profile
    raise EvaluationAbort(
        "synthetic engine bug",
        category=FailureCategory.ENGINE_BUG,
        patch=patch,
        candidate_id=candidate_id,
    )


def _flaky_high(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
) -> ScoredResult:
    index = _index(candidate_id)
    if index == 1:
        time.sleep(2.0)
    if index == 2:
        raise RuntimeError("synthetic evaluator failure")
    return _perfect_high(
        patch,
        feedstock_id,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
    )


def test_stub_high_self_parity_withholds_trust_verdict(tmp_path: Path) -> None:
    result = run_fidelity_correlation(
        _doe(),
        _mixed_perfect_fast,
        _mixed_perfect_high,
        top_k=(3,),
        per_eval_timeout_s=2.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={},
        objective_names=("oxygen_kg", "energy_kWh"),
        artifact_dir=tmp_path,
    )

    assert result.feasible_infeasible_agreement == 1.0
    assert result.top_k_recall[3] == 1.0
    assert result.spearman_by_objective["oxygen_kg"] == pytest.approx(1.0)
    assert result.spearman_by_objective[
        ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC
    ] == pytest.approx(1.0)
    assert result.fast_screen_trustworthy is False
    assert result.confidence == "inconclusive"
    assert result.notes == ("internal-analytical vs internal-analytical diagnostic, not authoritative",)

    payload = json.loads(Path(result.artifact_paths["json"]).read_text())
    assert payload["fast_screen_trustworthy"] is False
    assert payload["reason"] == "internal-analytical vs internal-analytical diagnostic, not authoritative"
    # The canonical internal-analytical arm is diagnostic evidence, not an
    # available certifying runtime. Perfect self-parity must therefore retain
    # backend_status="unavailable" and withhold the trust verdict.
    assert {
        key: payload["backend_arms"]["fast"][key]
        for key in (
            "tier",
            "fidelity_name",
            "backend_name",
            "backend_status",
            "authoritative",
        )
    } == {
        "tier": "fast",
        "fidelity_name": "fast",
        "backend_name": "internal-analytical",
        "backend_status": "unavailable",
        "authoritative": False,
    }
    assert payload["backend_arms"]["fast"]["evidence_class"] == "internal-analytical"
    assert payload["backend_arms"]["fast"]["degradation_reason"] == "unavailable"
    assert payload["backend_arms"]["fast"]["certification_allowed"] is False
    assert {
        key: payload["backend_arms"]["high"][key]
        for key in (
            "tier",
            "fidelity_name",
            "backend_name",
            "backend_status",
            "authoritative",
        )
    } == {
        "tier": "high",
        "fidelity_name": "high",
        "backend_name": "internal-analytical",
        "backend_status": "unavailable",
        "authoritative": False,
    }
    assert payload["backend_arms"]["high"]["evidence_class"] == "internal-analytical"
    assert payload["backend_arms"]["high"]["degradation_reason"] == "unavailable"
    assert payload["backend_arms"]["high"]["certification_allowed"] is False


def test_authoritative_high_correlation_is_trustworthy_and_writes_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(WARM_WORKERS_ENV, "0")

    result = run_fidelity_correlation(
        _doe(),
        _mixed_perfect_fast,
        _authoritative_mixed_perfect_high,
        top_k=(3,),
        per_eval_timeout_s=2.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={"fidelities": {"fast": {"backend_name": "internal-analytical"}, "high": {"backend_name": "alphamelts"}}},
        objective_names=("oxygen_kg", "energy_kWh"),
        artifact_dir=tmp_path,
    )

    assert result.fast_screen_trustworthy is True
    assert result.confidence == "high"
    assert result.n_samples_compared == 8
    assert result.n_samples_dropped == 0
    assert result.feasible_infeasible_agreement == 1.0
    assert result.top_k_recall[3] == 1.0
    assert result.spearman_by_objective["oxygen_kg"] == pytest.approx(1.0)
    assert result.spearman_by_objective[
        ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC
    ] == pytest.approx(1.0)

    payload = json.loads(Path(result.artifact_paths["json"]).read_text())
    assert payload["fast_screen_trustworthy"] is True
    assert payload["reason"] == ""
    assert payload["backend_arms"]["high"]["backend_name"] == "alphamelts"
    assert payload["backend_arms"]["high"]["backend_status"] == "ok"
    assert payload["backend_arms"]["high"]["authoritative"] is True
    assert payload["backend_arms"]["high"]["evidence_class"] == "melts"
    assert payload["backend_arms"]["high"]["runtime_status"] == "ok"
    assert payload["backend_arms"]["high"]["certification_allowed"] is True
    assert payload["top_k_recall"]["3"] == 1.0
    assert Path(result.artifact_paths["markdown"]).read_text().startswith(
        "# Fidelity Correlation Report"
    )
    artifact_restored = FidelityCorrelationResult.from_dict(payload, schema=_schema())
    assert artifact_restored.to_dict() == result.to_dict()
    restored = FidelityCorrelationResult.from_dict(
        json.loads(json.dumps(result.to_dict())), schema=_schema()
    )
    assert restored.to_dict() == result.to_dict()


def test_cached_real_all_ok_arm_inherits_cache_authority_and_writes_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(WARM_WORKERS_ENV, "0")
    cache_config = {
        "db_path": str(tmp_path / "pt1-cache.db"),
        "miss_policy": "fail-loud",
        "authorized_backend_name": "alphamelts",
    }

    result = run_fidelity_correlation(
        _doe(),
        _authoritative_cached_real_fast,
        _authoritative_mixed_perfect_high,
        top_k=(3,),
        per_eval_timeout_s=2.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={
            "fidelities": {
                "fast": {
                    "backend_name": "cached-real",
                    "hours": 1,
                    "reduced_real_cache": cache_config,
                },
                "high": {"backend_name": "alphamelts", "hours": 1},
            }
        },
        objective_names=("oxygen_kg", "energy_kWh"),
        artifact_dir=tmp_path,
    )

    assert result.fast_screen_trustworthy is True
    payload = json.loads(Path(result.artifact_paths["json"]).read_text())
    fast = payload["backend_arms"]["fast"]
    assert fast["backend_name"] == "cached-real"
    assert fast["backend_status"] == "ok"
    assert fast["authoritative"] is True
    assert fast["cache_state"] == "cached_real"
    assert fast["evidence_class"] == "melts"
    assert fast["runtime_status"] == "ok"
    assert fast["label_source"] == "cached-real"
    assert fast["certification_allowed"] is True
    assert "requires_inherited_evidence_class" not in fast


def test_cached_real_all_ok_arm_without_inherited_evidence_degrades_without_crash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(WARM_WORKERS_ENV, "0")

    result = run_fidelity_correlation(
        _doe(),
        _authoritative_cached_real_fast,
        _authoritative_mixed_perfect_high,
        top_k=(3,),
        # The production timeout is a hang guard, not a performance budget: these use test
        # evaluators, and the 1 s timing branch is forced by the injected clock above.
        per_eval_timeout_s=DEFAULT_PROCESS_TASK_TIMEOUT_SECONDS,
        feedstock_id=FEEDSTOCK_ID,
        profile={
            "fidelities": {
                "fast": {"backend_name": "cached-real", "hours": 1},
                "high": {"backend_name": "alphamelts", "hours": 1},
            }
        },
        objective_names=("oxygen_kg", "energy_kWh"),
        artifact_dir=tmp_path,
    )

    payload = json.loads(Path(result.artifact_paths["json"]).read_text())
    fast = payload["backend_arms"]["fast"]
    assert fast["backend_name"] == "cached-real"
    assert fast["backend_status"] == "ok"
    assert fast["authoritative"] is False
    assert fast["cache_state"] == "cached_real"
    assert fast["runtime_status"] == "ok"
    assert fast["requires_inherited_evidence_class"] is True
    assert "evidence_class" not in fast
    assert "certification_allowed" not in fast


def test_cached_real_mixed_evidence_classes_cannot_certify() -> None:
    task = fidelity_module._FidelityTask(
        index=0,
        tier="fast",
        fn=_authoritative_cached_real_fast,
        patch=RecipePatch({}),
        feedstock_id=FEEDSTOCK_ID,
        fidelity="fast",
        profile={"fidelities": {"fast": {"backend_name": "cached-real"}}},
        candidate_id="fidelity-doe-000000-fast",
        kwargs={},
    )
    results = []
    for index, evidence_class in enumerate(("melts", "magemin")):
        result = _result(
            f"fidelity-doe-{index:06d}-fast",
            oxygen_kg=1.0,
            energy_kwh=2.0,
            backend_name="cached-real",
            backend_status="ok",
        )
        results.append(
            replace(
                result,
                run_reference=replace(
                    result.run_reference,
                    evidence_class=evidence_class,
                ),
            )
        )

    arm = fidelity_module._arm_backend_authority(
        "fast",
        "fast",
        (task,),
        results,
    )

    assert arm["authoritative"] is False
    assert arm["requires_inherited_evidence_class"] is True
    assert "evidence_class" not in arm


def test_real_backend_mixed_evidence_classes_cannot_certify() -> None:
    task = fidelity_module._FidelityTask(
        index=0,
        tier="high",
        fn=_authoritative_mixed_perfect_high,
        patch=RecipePatch({}),
        feedstock_id=FEEDSTOCK_ID,
        fidelity="high",
        profile={"fidelities": {"high": {"backend_name": "alphamelts"}}},
        candidate_id="fidelity-doe-000000-high",
        kwargs={},
    )
    results = []
    for index, evidence_class in enumerate(("melts", "magemin")):
        result = _result(
            f"fidelity-doe-{index:06d}-high",
            oxygen_kg=1.0,
            energy_kwh=2.0,
            backend_name="alphamelts",
            backend_status="ok",
        )
        assert result.run_reference is not None
        results.append(
            replace(
                result,
                run_reference=replace(
                    result.run_reference,
                    evidence_class=evidence_class,
                ),
            )
        )

    arm = fidelity_module._arm_backend_authority(
        "high",
        "high",
        (task,),
        results,
    )

    assert arm["backend_name"] == "alphamelts"
    assert arm["backend_status"] == "ok"
    assert arm["authoritative"] is False
    assert "evidence_class" not in arm
    assert "certification_allowed" not in arm

def test_real_backend_same_result_evidence_carrier_disagreement_cannot_certify() -> None:
    task = fidelity_module._FidelityTask(
        index=0,
        tier="high",
        fn=_authoritative_mixed_perfect_high,
        patch=RecipePatch({}),
        feedstock_id=FEEDSTOCK_ID,
        fidelity="high",
        profile={"fidelities": {"high": {"backend_name": "alphamelts"}}},
        candidate_id="fidelity-doe-000000-high",
        kwargs={},
    )
    result = _result(
        task.candidate_id,
        oxygen_kg=1.0,
        energy_kwh=2.0,
        backend_name="alphamelts",
        backend_status="ok",
    )
    assert result.run_reference is not None
    result = replace(
        result,
        run_reference=RunReference(
            status="ok",
            trace={
                "backend_name": "alphamelts",
                "backend_status": "ok",
                "backend_authoritative": True,
                "evidence_class": "diagnostic-shadow",
            },
            backend_name="alphamelts",
            backend_status="ok",
            backend_authoritative=True,
            evidence_class="melts",
        ),
    )

    arm = fidelity_module._arm_backend_authority("high", "high", (task,), (result,))

    assert arm["backend_name"] == "alphamelts"
    assert arm["backend_status"] == "ok"
    assert arm["authoritative"] is False
    assert "evidence_class" not in arm
    assert "certification_allowed" not in arm

    queued_arm = fidelity_module._arm_backend_authority(
        "high",
        "high",
        (task,),
        (fidelity_module._queue_safe_result(result),),
    )
    assert queued_arm["authoritative"] is False
    assert "evidence_class" not in queued_arm
    assert "certification_allowed" not in queued_arm


def test_real_backend_same_result_status_and_authority_disagreement_cannot_certify() -> None:
    task = fidelity_module._FidelityTask(
        index=0,
        tier="high",
        fn=_authoritative_mixed_perfect_high,
        patch=RecipePatch({}),
        feedstock_id=FEEDSTOCK_ID,
        fidelity="high",
        profile={"fidelities": {"high": {"backend_name": "alphamelts"}}},
        candidate_id="fidelity-doe-000000-high",
        kwargs={},
    )
    result = _result(
        task.candidate_id,
        oxygen_kg=1.0,
        energy_kwh=2.0,
        backend_name="alphamelts",
        backend_status="ok",
    )
    result = replace(
        result,
        run_reference=RunReference(
            status="ok",
            trace={
                "backend_name": "alphamelts",
                "backend_status": "ok",
                "backend_authoritative": True,
                "evidence_class": "melts",
            },
            backend_name="alphamelts",
            backend_status="unavailable",
            backend_authoritative=False,
            evidence_class="melts",
        ),
    )

    arm = fidelity_module._arm_backend_authority("high", "high", (task,), (result,))

    assert arm["backend_name"] == "alphamelts"
    assert arm["backend_status"] == "mixed:ok,unavailable"
    assert arm["authoritative"] is False
    assert arm["certification_allowed"] is False

    queued_arm = fidelity_module._arm_backend_authority(
        "high",
        "high",
        (task,),
        (fidelity_module._queue_safe_result(result),),
    )
    assert queued_arm["authoritative"] is False
    assert queued_arm["certification_allowed"] is False


def test_real_backend_inherited_evidence_requirement_cannot_certify() -> None:
    task = fidelity_module._FidelityTask(
        index=0,
        tier="high",
        fn=_authoritative_mixed_perfect_high,
        patch=RecipePatch({}),
        feedstock_id=FEEDSTOCK_ID,
        fidelity="high",
        profile={"fidelities": {"high": {"backend_name": "alphamelts"}}},
        candidate_id="fidelity-doe-000000-high",
        kwargs={},
    )
    result = _result(
        task.candidate_id,
        oxygen_kg=1.0,
        energy_kwh=2.0,
        backend_name="alphamelts",
        backend_status="ok",
    )
    assert result.run_reference is not None
    result = replace(
        result,
        run_reference=replace(
            result.run_reference,
            product_summary={
                **dict(result.run_reference.product_summary),
                "backend_name": "alphamelts",
                "backend_status": "ok",
                "backend_authoritative": True,
                "evidence_class": "melts",
                "certification_allowed": True,
                "requires_inherited_evidence_class": True,
            },
        ),
    )

    arm = fidelity_module._arm_backend_authority("high", "high", (task,), (result,))

    assert arm["backend_name"] == "alphamelts"
    assert arm["backend_status"] == "ok"
    assert arm["authoritative"] is False
    assert arm["evidence_class"] == "melts"
    assert arm["certification_allowed"] is False

    queued_arm = fidelity_module._arm_backend_authority(
        "high",
        "high",
        (task,),
        (fidelity_module._queue_safe_result(result),),
    )
    assert queued_arm["authoritative"] is False
    assert queued_arm["certification_allowed"] is False


def test_real_backend_result_without_presented_evidence_cannot_certify() -> None:
    task = fidelity_module._FidelityTask(
        index=0,
        tier="high",
        fn=_authoritative_mixed_perfect_high,
        patch=RecipePatch({}),
        feedstock_id=FEEDSTOCK_ID,
        fidelity="high",
        profile={"fidelities": {"high": {"backend_name": "alphamelts"}}},
        candidate_id="fidelity-doe-000000-high",
        kwargs={},
    )
    reference = RunReference(
        status="ok",
        trace={
            "backend_name": "alphamelts",
            "backend_status": "ok",
            "backend_authoritative": True,
        },
        backend_name="alphamelts",
        backend_status="ok",
        backend_authoritative=True,
    )
    object.__setattr__(reference, "evidence_class", None)
    object.__setattr__(reference, "certification_allowed", None)
    result = replace(
        _result(
            task.candidate_id,
            oxygen_kg=1.0,
            energy_kwh=2.0,
            backend_name="alphamelts",
            backend_status="ok",
        ),
        run_reference=reference,
    )

    arm = fidelity_module._arm_backend_authority("high", "high", (task,), (result,))

    assert arm["backend_name"] == "alphamelts"
    assert arm["backend_status"] == "ok"
    assert arm["authoritative"] is False
    assert "evidence_class" not in arm
    assert "certification_allowed" not in arm


@pytest.mark.parametrize(
    "presented_name",
    ("mixed:alphamelts,   ", "mixed:mixed:alphamelts"),
)
def test_real_backend_malformed_result_name_cannot_certify(
    presented_name: str,
) -> None:
    task = fidelity_module._FidelityTask(
        index=0,
        tier="high",
        fn=_authoritative_mixed_perfect_high,
        patch=RecipePatch({}),
        feedstock_id=FEEDSTOCK_ID,
        fidelity="high",
        profile={"fidelities": {"high": {"backend_name": "alphamelts"}}},
        candidate_id="fidelity-doe-000000-high",
        kwargs={},
    )
    result = _result(
        task.candidate_id,
        oxygen_kg=1.0,
        energy_kwh=2.0,
        backend_name="alphamelts",
        backend_status="ok",
    )
    assert result.run_reference is not None
    result = replace(
        result,
        run_reference=replace(
            result.run_reference,
            product_summary={"backend_name": presented_name},
        ),
    )

    arm = fidelity_module._arm_backend_authority("high", "high", (task,), (result,))

    assert arm["authoritative"] is False
    assert arm["backend_name"].startswith("mixed:")


def test_registered_diagnostic_backend_name_demotes_authority_without_changing_status() -> None:
    backend_name = "diagnostic-shadow"
    task = fidelity_module._FidelityTask(
        index=0,
        tier="high",
        fn=_authoritative_mixed_perfect_high,
        patch=RecipePatch({}),
        feedstock_id=FEEDSTOCK_ID,
        fidelity="high",
        profile={"fidelities": {"high": {"backend_name": backend_name}}},
        candidate_id="fidelity-doe-000000-high",
        kwargs={},
    )
    result = _result(
        task.candidate_id,
        oxygen_kg=1.0,
        energy_kwh=2.0,
        backend_name=backend_name,
        backend_status="ok",
    )

    arm = fidelity_module._arm_backend_authority("high", "high", (task,), (result,))

    assert arm["backend_name"] == backend_name
    assert arm["backend_status"] == "ok"
    assert arm["evidence_class"] == backend_name
    assert arm["authoritative"] is False


def test_real_backend_preserves_presented_denied_evidence_and_cannot_certify() -> None:
    task = fidelity_module._FidelityTask(
        index=0,
        tier="high",
        fn=_authoritative_mixed_perfect_high,
        patch=RecipePatch({}),
        feedstock_id=FEEDSTOCK_ID,
        fidelity="high",
        profile={"fidelities": {"high": {"backend_name": "alphamelts"}}},
        candidate_id="fidelity-doe-000000-high",
        kwargs={},
    )
    result = _result(
        task.candidate_id,
        oxygen_kg=1.0,
        energy_kwh=2.0,
        backend_name="alphamelts",
        backend_status="ok",
    )
    assert result.run_reference is not None
    result = replace(
        result,
            run_reference=replace(
                result.run_reference,
                evidence_class="diagnostic-shadow",
                certification_allowed=False,
            ),
    )

    arm = fidelity_module._arm_backend_authority("high", "high", (task,), (result,))

    assert arm["backend_name"] == "alphamelts"
    assert arm["backend_status"] == "ok"
    assert arm["evidence_class"] == "diagnostic-shadow"
    assert arm["certification_allowed"] is False
    assert arm["authoritative"] is False


def test_fidelity_pair_drops_unequal_evalspec_hours_and_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run_eval_batch(tasks, timeout_s, *, max_workers):
        del timeout_s, max_workers
        outcomes = {}
        for task in tasks:
            result = _result(
                task.candidate_id,
                oxygen_kg=float(task.index + 1),
                energy_kwh=10.0,
                backend_name="alphamelts",
                backend_status="ok",
            )
            spec = replace(
                result.eval_spec,
                hours=1 if task.tier == "fast" else 2,
                bounds_digest=(
                    "fast-bounds" if task.tier == "fast" else "high-bounds"
                ),
            )
            outcomes[(task.tier, task.index)] = (
                replace(result, eval_spec=spec),
                None,
            )
        return outcomes

    monkeypatch.setattr(fidelity_module, "_run_eval_batch", fake_run_eval_batch)
    result = run_fidelity_correlation(
        _doe(2),
        _perfect_fast,
        _perfect_high,
        per_eval_timeout_s=1.0,
        feedstock_id=FEEDSTOCK_ID,
        objective_names=("oxygen_kg",),
    )

    assert result.n_samples_compared == 0
    assert result.n_samples_dropped == 2
    assert all(
        drop["reason"] == "incompatible_evalspec"
        for drop in result.dropped_evaluations
    )
    assert all(
        "hours" in drop["message"] and "bounds_digest" in drop["message"]
        for drop in result.dropped_evaluations
    )


@pytest.mark.parametrize("missing_arm", ("both", "fast", "high"))
def test_fidelity_pair_rejects_missing_evalspec(missing_arm: str) -> None:
    fast = _result(
        "fidelity-doe-000000-fast",
        oxygen_kg=1.0,
        energy_kwh=10.0,
        backend_name="alphamelts",
        backend_status="ok",
    )
    high = _result(
        "fidelity-doe-000000-high",
        oxygen_kg=1.0,
        energy_kwh=10.0,
        backend_name="alphamelts",
        backend_status="ok",
    )
    if missing_arm in {"both", "fast"}:
        fast = replace(fast, eval_spec=None)
    if missing_arm in {"both", "high"}:
        high = replace(high, eval_spec=None)

    mismatch = fidelity_module._pair_evalspec_mismatch(fast, high)

    assert mismatch is not None
    assert "missing" in mismatch


def test_missing_declared_objective_in_arm_withholds_inconclusive_and_names_metric(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(WARM_WORKERS_ENV, "0")

    result = run_fidelity_correlation(
        _doe(),
        _perfect_fast,
        _authoritative_high_missing_energy_objective,
        top_k=(3,),
        # The production timeout is a hang guard, not a performance budget: these use test
        # evaluators, and the 1 s timing branch is forced by the injected clock above.
        per_eval_timeout_s=DEFAULT_PROCESS_TASK_TIMEOUT_SECONDS,
        feedstock_id=FEEDSTOCK_ID,
        profile={"fidelities": {"fast": {"backend_name": "internal-analytical"}, "high": {"backend_name": "alphamelts"}}},
        objective_names=("oxygen_kg", "energy_kWh"),
        artifact_dir=tmp_path,
    )

    assert result.fast_screen_trustworthy is False
    assert result.confidence == "inconclusive"
    assert result.spearman_by_objective[ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC] is None
    assert any(
        (
            f"declared objective '{ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC}' "
            "missing in high arm"
        ) in note
        for note in result.notes
    )

    payload = json.loads(Path(result.artifact_paths["json"]).read_text())
    assert payload["fast_screen_trustworthy"] is False
    assert ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC in payload["reason"] or any(
        ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC in note for note in payload["notes"]
    )


def test_anti_correlated_scores_fail_verdict() -> None:
    result = run_fidelity_correlation(
        _doe(),
        _perfect_fast,
        _anti_high,
        top_k=(3,),
        per_eval_timeout_s=2.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={},
        objective_names=("oxygen_kg", "energy_kWh"),
    )

    assert result.fast_screen_trustworthy is False
    assert result.spearman_by_objective["oxygen_kg"] == pytest.approx(-1.0)
    assert result.spearman_by_objective[
        ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC
    ] == pytest.approx(-1.0)
    assert result.top_k_recall[3] < 1.0


def test_thresholds_are_non_null_and_provenance_tagged() -> None:
    result = run_fidelity_correlation(
        _doe(),
        _mixed_perfect_fast,
        _mixed_perfect_high,
        top_k=(3,),
        per_eval_timeout_s=2.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={},
        objective_names=("oxygen_kg",),
    )

    assert result.thresholds
    for threshold in result.thresholds.values():
        assert threshold["value"] is not None
        assert threshold["source_type"] in {
            "literature",
            "engineering_envelope",
            "profile",
        }
        assert threshold["source"]
        if threshold["source_type"] == "literature":
            source = threshold["source"].lower()
            assert any(token in source for token in ("doi", "pmid", "http://", "https://"))

    broken = dict(DEFAULT_THRESHOLD_PROFILE)
    broken["spearman_min"] = {"value": None, "source_type": "profile", "source": "test"}
    with pytest.raises(ValueError, match="spearman_min threshold value is required"):
        run_fidelity_correlation(
            _doe(),
            _perfect_fast,
            _perfect_high,
            top_k=(3,),
            per_eval_timeout_s=2.0,
            feedstock_id=FEEDSTOCK_ID,
            profile={},
            thresholds=broken,
        )


def test_fake_literature_threshold_without_checkable_reference_fails() -> None:
    broken = dict(DEFAULT_THRESHOLD_PROFILE)
    broken["spearman_min"] = {
        "value": 0.8,
        "source_type": "literature",
        "source": "Akoglu 2018 says strong correlation",
    }

    with pytest.raises(ValueError, match="DOI, PMID, or URL"):
        run_fidelity_correlation(
            _doe(),
            _mixed_perfect_fast,
            _mixed_perfect_high,
            top_k=(3,),
            per_eval_timeout_s=2.0,
            feedstock_id=FEEDSTOCK_ID,
            profile={},
            objective_names=("oxygen_kg",),
            thresholds=broken,
        )


def test_fidelity_unlimited_wait_and_slot_abort(tmp_path, monkeypatch):
    from simulator.engine_pool import _EngineSlotUnavailable
    from simulator.optimize.evaluate import BackendUnavailableAbort

    monkeypatch.delenv(pool_module.EVAL_TIMEOUT_ENV, raising=False)
    monkeypatch.setenv(WARM_WORKERS_ENV, "0")
    _install_delayed_fidelity_results(
        monkeypatch, worker_elapsed_s=1200, parent_wake_s=1201,
    )
    result = run_fidelity_correlation(
        _doe(), _perfect_fast, _perfect_high, feedstock_id=FEEDSTOCK_ID,
        per_eval_timeout_s=None, artifact_dir=tmp_path,
    )
    assert result.n_samples_compared == result.n_samples_total

    def stalled(patch, feedstock_id, fidelity, *, profile, candidate_id=None):
        raise BackendUnavailableAbort("slot", patch=patch) from _EngineSlotUnavailable("stalled")

    with pytest.raises(_EngineSlotUnavailable, match="stalled"):
        run_fidelity_correlation(
            _doe(), stalled, _perfect_high, feedstock_id=FEEDSTOCK_ID,
            per_eval_timeout_s=1.0,
        )


_stalled_slot_calls = 0


def _stalled_slot(patch, feedstock_id, fidelity, *, profile, candidate_id=None):
    """The first call reports a stalled slot, the next one is still busy when stopped."""
    global _stalled_slot_calls
    from simulator.engine_pool import _EngineSlotUnavailable

    _stalled_slot_calls += 1
    if _stalled_slot_calls > 1:
        time.sleep(600)
    raise _EngineSlotUnavailable("stalled")


def _abort_with_unread_tasks(caught):
    """Leave more task bytes unread than a pipe holds, then exit."""
    from simulator.engine_pool import _EngineSlotUnavailable

    os.environ[WARM_WORKERS_ENV] = "0"
    fidelity_module.os.cpu_count = lambda: 1
    try:
        run_fidelity_correlation(
            _doe(), _stalled_slot, _stalled_slot, feedstock_id=FEEDSTOCK_ID,
            per_eval_timeout_s=None, profile={"padding": "x" * 1_000_000},
        )
    except _EngineSlotUnavailable:
        caught.set()


def test_slot_abort_with_unread_tasks_lets_the_process_exit():
    ctx = multiprocessing.get_context("spawn")
    caught = ctx.Event()
    process = ctx.Process(target=_abort_with_unread_tasks, args=(caught,))
    process.start()
    try:
        assert caught.wait(120)
        process.join(30)
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.kill()
        process.join()


def test_feasible_arm_without_numeric_objective_withholds_ranks(tmp_path, monkeypatch):
    monkeypatch.setenv(WARM_WORKERS_ENV, "0")
    _install_delayed_fidelity_results(monkeypatch, worker_elapsed_s=0.5, parent_wake_s=2)

    def missing(patch, feedstock_id, fidelity, *, profile, candidate_id=None):
        result = _perfect_high(patch, feedstock_id, fidelity, profile=profile, candidate_id=candidate_id)
        values = tuple(replace(v, value=None) for v in result.objectives.values)
        return replace(result, objectives=replace(result.objectives, values=values))

    result = run_fidelity_correlation(
        _doe(), _perfect_fast, missing, top_k=(2,), objective_names=("oxygen_kg",),
        per_eval_timeout_s=10, feedstock_id=FEEDSTOCK_ID, artifact_dir=tmp_path,
    )
    payload = json.loads(Path(result.artifact_paths["json"]).read_text())
    assert payload["reason"].startswith("Incomplete DOE")
    assert "oxygen_kg" in payload["reason"] and "high arm" in payload["reason"]
    assert result.spearman_by_objective == {"oxygen_kg": None}
    assert result.top_k_recall == {2: None}
    assert result.feasible_infeasible_agreement is None


def test_timeout_and_errors_are_dropped_excluded_and_cap_respected(
    tmp_path: Path,
) -> None:
    result = run_fidelity_correlation(
        _doe(n_samples=6),
        _perfect_fast,
        _flaky_high,
        top_k=(2,),
        per_eval_timeout_s=1.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={},
        objective_names=("oxygen_kg",),
        artifact_dir=tmp_path,
        max_samples=4,
    )

    assert result.fast_screen_trustworthy is False
    assert result.confidence == "low"
    assert result.n_samples_total == 4
    assert result.n_samples_compared == 2
    assert result.n_samples_dropped == 2
    assert {drop["reason"] for drop in result.dropped_evaluations} == {
        "timeout",
        "error",
    }
    assert all(drop["tier"] == "high" for drop in result.dropped_evaluations)
    assert any("min_compared_fraction" in note for note in result.notes)
    payload = json.loads(Path(result.artifact_paths["json"]).read_text())
    assert payload["n_samples_dropped"] == 2
    assert payload["spearman_by_objective"] == {"oxygen_kg": None}
    assert payload["feasible_infeasible_agreement"] is None
    assert payload["top_k_recall"] == {"2": None}
    indices = sorted({drop["sample_index"] for drop in result.dropped_evaluations})
    markdown = Path(result.artifact_paths["markdown"]).read_text()
    assert payload["reason"] == f"Incomplete DOE, 2 pairs unavailable for comparison at sample indices {indices}"
    assert payload["reason"] in markdown
    assert payload["dropped_evaluations"][0]["reason"] in {"timeout", "error"}


@pytest.mark.parametrize(
    "max_samples",
    [
        pytest.param(True, id="bool"),
        pytest.param(3.5, id="float"),
        pytest.param("3", id="string"),
        pytest.param(0, id="zero"),
        pytest.param(-1, id="negative"),
    ],
)
def test_max_samples_rejects_non_positive_or_coerced_values(max_samples: object) -> None:
    with pytest.raises(ValueError, match="max_samples"):
        run_fidelity_correlation(
            _doe(n_samples=6),
            _perfect_fast,
            _perfect_high,
            top_k=(2,),
            per_eval_timeout_s=1.0,
            feedstock_id=FEEDSTOCK_ID,
            profile={},
            objective_names=("oxygen_kg",),
            max_samples=max_samples,  # type: ignore[arg-type]
        )


def test_all_evaluations_dropped_withholds_without_crash() -> None:
    result = run_fidelity_correlation(
        _doe(n_samples=3),
        _always_error,
        _always_error,
        top_k=(2,),
        per_eval_timeout_s=2.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={},
        objective_names=("oxygen_kg",),
    )

    assert result.fast_screen_trustworthy is False
    assert result.confidence == "low"
    assert result.n_samples_compared == 0
    assert result.n_samples_dropped == 6


def test_single_compared_sample_withholds_when_spearman_undefined() -> None:
    result = run_fidelity_correlation(
        _doe(n_samples=1),
        _perfect_fast,
        _perfect_high,
        top_k=(1,),
        per_eval_timeout_s=2.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={},
        objective_names=("oxygen_kg",),
    )

    assert result.fast_screen_trustworthy is False
    assert result.spearman_by_objective["oxygen_kg"] is None
    assert any("rank correlation undefined" in note for note in result.notes)


def test_constant_scores_make_spearman_unavailable_and_withhold() -> None:
    result = run_fidelity_correlation(
        _doe(),
        _constant_mixed,
        _constant_mixed,
        top_k=(3,),
        per_eval_timeout_s=2.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={},
        objective_names=("oxygen_kg",),
    )

    assert result.fast_screen_trustworthy is False
    assert result.feasible_infeasible_agreement == 1.0
    assert result.spearman_by_objective["oxygen_kg"] is None


def test_top_k_recall_unavailable_when_sample_count_below_k() -> None:
    result = run_fidelity_correlation(
        _doe(n_samples=2),
        _mixed_perfect_fast,
        _mixed_perfect_high,
        top_k=(3,),
        per_eval_timeout_s=2.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={},
        objective_names=("oxygen_kg",),
    )

    assert result.fast_screen_trustworthy is False
    assert result.top_k_recall[3] is None
    assert any("top-K recall unavailable" in note for note in result.notes)


@pytest.mark.parametrize(
    ("fast_fn", "high_fn"),
    (
        (_perfect_fast, _perfect_high),
        (_all_infeasible, _all_infeasible),
    ),
)
def test_single_feasibility_class_makes_agreement_unavailable_and_withholds(
    fast_fn, high_fn
) -> None:
    result = run_fidelity_correlation(
        _doe(),
        fast_fn,
        high_fn,
        top_k=(3,),
        per_eval_timeout_s=2.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={},
        objective_names=("oxygen_kg",),
    )

    assert result.fast_screen_trustworthy is False
    assert result.confidence == "low"
    assert result.feasible_infeasible_agreement is None
    assert any("feasibility agreement unavailable" in note for note in result.notes)


def test_evaluation_abort_reason_uses_failure_category_value() -> None:
    result = run_fidelity_correlation(
        _doe(n_samples=1),
        _perfect_fast,
        _engine_abort,
        top_k=(1,),
        per_eval_timeout_s=2.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={},
        objective_names=("oxygen_kg",),
    )

    assert result.dropped_evaluations[0]["reason"] == "engine_bug"


# Env var the patch-recording spy reads to find its sink file. Each
# run_fidelity_correlation eval runs in a forked/spawned subprocess, so an
# in-memory sink would never reach the parent; the spy appends every received
# patch's knob values to this shared-filesystem JSONL file instead.
_PATCH_SINK_ENV = "PYROLYSIS_TEST_PATCH_SINK"
_RUNTIME_SINK_ENV = "PYROLYSIS_TEST_RUNTIME_SINK"


def _patch_recording_spy(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
) -> ScoredResult:
    """Spy evaluator: record the sampled knob values, no real chemistry.

    Module-level so it survives both fork and spawn process start. Writes the
    received patch's numeric knob values to the sink file named by
    ``_PATCH_SINK_ENV`` (one JSON object per eval), then returns a deterministic
    feasible ScoredResult keyed off the candidate index.
    """

    del feedstock_id, fidelity, profile
    sink = os.environ[_PATCH_SINK_ENV]
    record = {".".join(path): val for path, val in patch.values.items()}
    with open(sink, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
    value = float(_index(candidate_id) // 2)
    return _result(candidate_id, oxygen_kg=value, energy_kwh=100.0 - value)


def _runtime_recording_spy(
    patch: RecipePatch,
    feedstock_id: str,
    fidelity: str,
    *,
    profile: dict[str, object],
    candidate_id: str | None = None,
    worker_runtime: object | None = None,
) -> ScoredResult:
    del patch, feedstock_id, fidelity, profile
    sink = os.environ[_RUNTIME_SINK_ENV]
    record = {
        "candidate_id": candidate_id,
        "pid": os.getpid(),
        "has_runtime": worker_runtime is not None,
    }
    with open(sink, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
    value = float(_index(candidate_id) // 2)
    return _result(candidate_id, oxygen_kg=value, energy_kwh=100.0 - value)


def test_fidelity_pool_reuses_warm_workers_and_cold_env_preserves_zero_drop_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warm_sink = tmp_path / "warm-runtime.jsonl"
    monkeypatch.setenv(_RUNTIME_SINK_ENV, str(warm_sink))
    monkeypatch.delenv(WARM_WORKERS_ENV, raising=False)

    warm_result = run_fidelity_correlation(
        _doe(n_samples=4),
        _runtime_recording_spy,
        _runtime_recording_spy,
        top_k=(2,),
        per_eval_timeout_s=2.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={"run": {"backend_name": "internal-analytical"}},
        objective_names=("oxygen_kg",),
    )

    warm_records = _recorded_values(warm_sink)
    assert warm_result.n_samples_total == 4
    assert warm_result.n_samples_compared == 4
    assert warm_result.n_samples_dropped == 0
    assert len(warm_records) == 8
    assert all(record["has_runtime"] for record in warm_records)
    assert len({record["pid"] for record in warm_records}) <= 4

    cold_sink = tmp_path / "cold-runtime.jsonl"
    monkeypatch.setenv(_RUNTIME_SINK_ENV, str(cold_sink))
    monkeypatch.setenv(WARM_WORKERS_ENV, "0")
    cold_result = run_fidelity_correlation(
        _doe(n_samples=4),
        _runtime_recording_spy,
        _runtime_recording_spy,
        top_k=(2,),
        per_eval_timeout_s=2.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={"run": {"backend_name": "internal-analytical"}},
        objective_names=("oxygen_kg",),
    )

    cold_records = _recorded_values(cold_sink)
    assert cold_result.to_dict() | {"artifact_paths": {}} == warm_result.to_dict() | {
        "artifact_paths": {}
    }
    warm_bytes = json.dumps(
        warm_result.to_dict() | {"artifact_paths": {}},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    cold_bytes = json.dumps(
        cold_result.to_dict() | {"artifact_paths": {}},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    assert warm_bytes == cold_bytes
    assert len(cold_records) == 8
    assert not any(record["has_runtime"] for record in cold_records)


def _midpoint_anchor(schema: RecipeSchema) -> RecipePatch:
    """Build an anchor pinning every sampled numeric knob to its bounds midpoint."""

    values: dict[tuple[str, ...], object] = {}
    for spec in schema.search_allowlist:
        if spec.kind == "categorical":
            assert spec.choices
            values[spec.path] = spec.choices[0]
        elif spec.kind == "int":
            values[spec.path] = int(round((float(spec.low) + float(spec.high)) / 2.0))
        else:
            values[spec.path] = (float(spec.low) + float(spec.high)) / 2.0
    return RecipePatch(values)


def _numeric_bands(schema: RecipeSchema, df: float) -> dict[str, tuple[float, float]]:
    """Per-knob anchored band [center - df*(hi-lo), center + df*(hi-lo)] about the midpoint."""

    bands: dict[str, tuple[float, float]] = {}
    for spec in schema.search_allowlist:
        if spec.kind == "categorical":
            continue
        low, high = float(spec.low), float(spec.high)
        center = (low + high) / 2.0
        half = df * (high - low)
        bands[".".join(spec.path)] = (center - half, center + half)
    return bands


def _recorded_values(sink: Path) -> list[dict[str, float]]:
    return [json.loads(line) for line in sink.read_text().splitlines() if line.strip()]


def test_anchor_constrains_sampled_patches_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Proves DoeSpec(anchor=...) is honored all the way through
    # run_fidelity_correlation: every sampled numeric knob must land inside the
    # tight anchored band, and the un-anchored full-range run must escape it.
    # If anchor/delta_fraction are not forwarded into sample_recipe_patches the
    # harness full-range samples and the band assertion below fails loudly.
    schema = _schema()
    df = 0.05
    bands = _numeric_bands(schema, df)
    anchor = _midpoint_anchor(schema)

    anchored_sink = tmp_path / "anchored.jsonl"
    monkeypatch.setenv(_PATCH_SINK_ENV, str(anchored_sink))
    run_fidelity_correlation(
        DoeSpec(
            schema=schema,
            n_samples=8,
            seed=42,
            sampler_name=DEPENDENCY_FREE_LHC_SAMPLER,
            anchor=anchor,
            delta_fraction=df,
        ),
        _patch_recording_spy,
        _patch_recording_spy,
        top_k=(3,),
        per_eval_timeout_s=2.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={},
        objective_names=("oxygen_kg",),
    )

    anchored = _recorded_values(anchored_sink)
    # fast + high fns are the same spy, so each of 8 samples is recorded twice.
    assert len(anchored) == 16
    for record in anchored:
        for knob, (lo, hi) in bands.items():
            value = float(record[knob])
            assert lo <= value <= hi, f"{knob} value {value} escaped anchored band [{lo}, {hi}]"

    # Complementary decisive check: full-range (anchor=None) must produce at
    # least one numeric value OUTSIDE the tight anchored band, proving the band
    # assertion above is not vacuously satisfied (e.g. by full-range sampling
    # that happens to be ignored).
    full_sink = tmp_path / "full.jsonl"
    monkeypatch.setenv(_PATCH_SINK_ENV, str(full_sink))
    run_fidelity_correlation(
        _doe(n_samples=8),
        _patch_recording_spy,
        _patch_recording_spy,
        top_k=(3,),
        per_eval_timeout_s=2.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={},
        objective_names=("oxygen_kg",),
    )
    full = _recorded_values(full_sink)
    escaped = any(
        not (lo <= float(record[knob]) <= hi)
        for record in full
        for knob, (lo, hi) in bands.items()
    )
    assert escaped, "full-range sampling never escaped the anchored band; test is not decisive"


def test_anchor_with_max_samples_truncation_stays_in_band_and_records_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    schema = _schema()
    df = 0.05
    bands = _numeric_bands(schema, df)
    anchor = _midpoint_anchor(schema)

    sink = tmp_path / "truncated.jsonl"
    monkeypatch.setenv(_PATCH_SINK_ENV, str(sink))
    result = run_fidelity_correlation(
        DoeSpec(
            schema=schema,
            n_samples=8,
            seed=42,
            sampler_name=DEPENDENCY_FREE_LHC_SAMPLER,
            anchor=anchor,
            delta_fraction=df,
        ),
        _patch_recording_spy,
        _patch_recording_spy,
        top_k=(3,),
        per_eval_timeout_s=2.0,
        feedstock_id=FEEDSTOCK_ID,
        profile={},
        objective_names=("oxygen_kg",),
        artifact_dir=tmp_path / "artifacts",
        max_samples=3,
    )

    recorded = _recorded_values(sink)
    assert result.n_samples_total == 3
    assert len(recorded) == 6
    for record in recorded:
        for knob, (lo, hi) in bands.items():
            value = float(record[knob])
            assert lo <= value <= hi, f"{knob} value {value} escaped anchored band [{lo}, {hi}]"

    payload = json.loads(Path(result.artifact_paths["json"]).read_text())
    doe_payload = payload["protocol"]["doe"]
    assert doe_payload["delta_fraction"] == df
    assert doe_payload["anchor"] == [
        {"path": ["campaigns", "C0", "temp_range_C"], "value": 485.0}
    ]
    artifact_restored = FidelityCorrelationResult.from_dict(payload, schema=schema)
    assert artifact_restored.protocol.doe.anchor is not None
    assert dict(artifact_restored.protocol.doe.anchor.values) == dict(anchor.values)
