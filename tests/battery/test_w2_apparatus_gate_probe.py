"""Temporary d-460 counterfactual probe for three zero-scoring rails."""

from __future__ import annotations

import ctypes
import errno
import gc
import hashlib
import json
import os
import threading
import time
from collections import defaultdict
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from typing import Any, Mapping

import pytest


_TARGET_RAILS = frozenset({"pyrolysis_yield", "alkali_shuttle", "SiO_evolution"})
_TARGET_REASONS = frozenset(
    {"method_unknown", "underdetermined_apparatus", "effusion_regime_unverified"}
)
_TARGET_ENGINE_NAMES = (
    "openimcc",
    "internal-analytical",
    "vaporock",
    "thermoengine",
)
_MEMORY_LIMIT_BYTES = 6 * 1024**3
_SOURCE_LIMIT_SECONDS = 20 * 60
_FIRST_SOURCE_ID = "nagahara-ozawa-1999-forsterite-surface-microstructures"
_DEFAULT_DESCRIPTION = (
    "engine-native input path on the unchanged row; no method, apparatus, "
    "or regime value is inferred"
)
_GATE_ONLY_STUB_REASON = "w2_gate_only_stub"


class _RUsageInfoV2(ctypes.Structure):
    _fields_ = [("ri_uuid", ctypes.c_uint8 * 16)] + [
        (name, ctypes.c_uint64)
        for name in (
            "ri_user_time",
            "ri_system_time",
            "ri_pkg_idle_wkups",
            "ri_interrupt_wkups",
            "ri_pageins",
            "ri_wired_size",
            "ri_resident_size",
            "ri_phys_footprint",
            "ri_proc_start_abstime",
            "ri_proc_exit_abstime",
            "ri_child_user_time",
            "ri_child_system_time",
            "ri_child_pkg_idle_wkups",
            "ri_child_interrupt_wkups",
            "ri_child_pageins",
            "ri_child_elapsed_abstime",
            "ri_diskio_bytesread",
            "ri_diskio_byteswritten",
        )
    ]


_LIBPROC = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
_LIBPROC.proc_pid_rusage.argtypes = [
    ctypes.c_int,
    ctypes.c_int,
    ctypes.POINTER(_RUsageInfoV2),
]
_LIBPROC.proc_pid_rusage.restype = ctypes.c_int
_LIBPROC.proc_listchildpids.argtypes = [
    ctypes.c_int,
    ctypes.POINTER(ctypes.c_int),
    ctypes.c_int,
]
_LIBPROC.proc_listchildpids.restype = ctypes.c_int


def _phys_footprint(pid: int) -> int:
    info = _RUsageInfoV2()
    result = _LIBPROC.proc_pid_rusage(
        ctypes.c_int(pid), ctypes.c_int(2), ctypes.byref(info)
    )
    if result != 0:
        error = ctypes.get_errno()
        if error == errno.ESRCH:
            return 0
        raise OSError(error, "proc_pid_rusage failed")
    return info.ri_phys_footprint


def _direct_child_pids(pid: int) -> tuple[int, ...]:
    capacity = 4096
    buffer = (ctypes.c_int * capacity)()
    returned_bytes = _LIBPROC.proc_listchildpids(
        ctypes.c_int(pid), buffer, ctypes.sizeof(buffer)
    )
    if returned_bytes < 0:
        raise OSError(ctypes.get_errno(), "proc_listchildpids failed")
    if returned_bytes >= ctypes.sizeof(buffer):
        raise RuntimeError("proc_listchildpids buffer may be truncated")
    count = returned_bytes // ctypes.sizeof(ctypes.c_int)
    return tuple(child for child in buffer[:count] if child > 0)


def _descendant_pids(root_pid: int | None = None) -> tuple[int, ...]:
    root_pid = root_pid or os.getpid()
    descendants: list[int] = []
    seen = {root_pid}
    pending = [root_pid]
    while pending:
        parent = pending.pop()
        for child in _direct_child_pids(parent):
            if child not in seen:
                seen.add(child)
                descendants.append(child)
                pending.append(child)
    return tuple(descendants)


class _ProcessTreeWatchdog:
    """Enforce the lane's physical-footprint and per-source limits."""

    def __init__(self) -> None:
        self.wall_started = time.monotonic()
        self.cpu_started = time.process_time()
        self._source = "<pytest-collection>"
        self._source_wall_started = self.wall_started
        self._source_cpu_started = self.cpu_started
        self._source_wall_used: defaultdict[str, float] = defaultdict(float)
        self._source_cpu_used: defaultdict[str, float] = defaultdict(float)
        self._source_phase_active = True
        self._stage = "watchdog_start"
        self._peak_bytes = 0
        self._peak_stage = self._stage
        self._last_children: tuple[int, ...] = ()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._termination_lock = threading.Lock()
        self._terminating = False
        self._thread = threading.Thread(target=self._watch, daemon=True)

    def start(self) -> None:
        self.sample_now()
        self._thread.start()

    def set_source(self, source: str) -> None:
        with self._lock:
            self._finish_source_phase_locked()
            self._source = source
            self._source_wall_started = time.monotonic()
            self._source_cpu_started = time.process_time()
            self._source_phase_active = True
            self._stage = "source_start"

    def _finish_source_phase_locked(self) -> None:
        if not self._source_phase_active:
            return
        self._source_wall_used[self._source] += (
            time.monotonic() - self._source_wall_started
        )
        self._source_cpu_used[self._source] += (
            time.process_time() - self._source_cpu_started
        )
        self._source_phase_active = False

    def finish_source_phase(self) -> None:
        with self._lock:
            self._finish_source_phase_locked()

    def _source_elapsed_locked(self) -> tuple[float, float]:
        wall = self._source_wall_used[self._source]
        cpu = self._source_cpu_used[self._source]
        if self._source_phase_active:
            wall += time.monotonic() - self._source_wall_started
            cpu += time.process_time() - self._source_cpu_started
        return wall, cpu

    def set_stage(self, stage: str) -> None:
        with self._lock:
            self._stage = stage

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            source_wall, source_cpu = self._source_elapsed_locked()
            return {
                "source": self._source,
                "stage": self._stage,
                "peak_stage": self._peak_stage,
                "peak_phys_footprint_bytes": self._peak_bytes,
                "children": list(self._last_children),
                "source_wall_seconds": source_wall,
                "source_cpu_seconds": source_cpu,
            }

    def sample_now(self) -> None:
        try:
            children = _descendant_pids()
            total_bytes = _phys_footprint(os.getpid()) + sum(
                _phys_footprint(pid) for pid in children
            )
        except BaseException as error:
            self._terminate(
                97,
                event="watchdog_sample_error",
                detail=f"{type(error).__name__}: {error}",
            )
            return
        with self._lock:
            self._last_children = children
            if total_bytes > self._peak_bytes:
                self._peak_bytes = total_bytes
                self._peak_stage = self._stage
            source_wall, source_cpu = self._source_elapsed_locked()
            over_memory = total_bytes > _MEMORY_LIMIT_BYTES
            over_time = (
                source_wall >= _SOURCE_LIMIT_SECONDS
                or source_cpu >= _SOURCE_LIMIT_SECONDS
            )
        if over_memory:
            self._terminate(97, event="memory_limit", current_bytes=total_bytes)
        if over_time:
            self._terminate(
                98,
                event="source_time_limit",
                elapsed_wall_seconds=source_wall,
                cpu_seconds=source_cpu,
            )

    def _watch(self) -> None:
        while not self._stop.wait(0.5):
            self.sample_now()

    def _terminate(self, exit_code: int, *, event: str, **detail: Any) -> None:
        with self._termination_lock:
            if self._terminating:
                return
            self._terminating = True
        snapshot = self.snapshot()
        try:
            children = _descendant_pids()
        except BaseException:
            children = tuple(snapshot["children"])
        payload = {
            "event": event,
            **snapshot,
            "children_to_kill": list(children),
            **detail,
        }
        try:
            os.write(1, (json.dumps(payload, separators=(",", ":")) + "\n").encode())
        except OSError:
            pass
        for child in reversed(children):
            try:
                os.kill(child, 9)
            except OSError:
                pass
        os._exit(exit_code)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)


_WATCHDOG = _ProcessTreeWatchdog()
_WATCHDOG.start()
_SHARED_INPUTS: tuple[Any, Any, Any] | None = None
_OPENIMCC_IMPORT_IDENTITY: dict[str, Any] | None = None
_BASELINE_BY_SOURCE: dict[str, dict[str, Any]] = {}


def _target_rail(observation: Any, score: Any) -> str | None:
    identity = observation.identity
    quantity = score.quantity_token(identity)
    formula = (
        identity.species.formula
        if getattr(identity, "species", None) is not None
        else ""
    )
    rail = score.rail_for_quantity(quantity, species_formula=formula)
    return None if rail is None else rail.value


def _shared_inputs() -> tuple[Any, Any, Any]:
    global _SHARED_INPUTS
    if _SHARED_INPUTS is not None:
        return _SHARED_INPUTS

    from pathlib import Path

    from simulator.battery import score

    _WATCHDOG.set_stage("load_score_context")
    root = Path(__file__).resolve().parents[2]
    context = score.load_score_context(root)
    _WATCHDOG.sample_now()
    engines = score.engines_from_names(_TARGET_ENGINE_NAMES)
    _WATCHDOG.set_stage("prepare_score_run")
    prepared = score._prepare_score_run(
        context,
        engines=engines,
        rail=None,
        work_id=None,
        limit=None,
        include_diagnostics=True,
        measured_only=False,
    )
    _WATCHDOG.sample_now()
    _SHARED_INPUTS = context, prepared, score
    return _SHARED_INPUTS


def pytest_generate_tests(metafunc: Any) -> None:
    if metafunc.function.__name__ != "test_w2_apparatus_gate_probe":
        return
    _WATCHDOG.set_stage("source_parameter_discovery")
    _context, prepared, score = _shared_inputs()
    candidate_source_ids = sorted(
        {
            observation.source_id
            for observation in prepared.refs
            if observation.source_id
            and _target_rail(observation, score) in _TARGET_RAILS
        }
    )
    requested_source = os.environ.get("W2_PROBE_SOURCE_ID") or None
    if requested_source != "all":
        selected_source = requested_source or _FIRST_SOURCE_ID
        if selected_source not in candidate_source_ids:
            raise pytest.UsageError(
                f"selected source {selected_source!r} has no target-rail references"
            )
        candidate_source_ids = [selected_source]
    source_ids = []
    for source_id in candidate_source_ids:
        _WATCHDOG.set_source(source_id)
        baseline = _baseline_for_source(source_id)
        _WATCHDOG.finish_source_phase()
        _WATCHDOG.sample_now()
        if baseline is not None:
            _BASELINE_BY_SOURCE[source_id] = baseline
            source_ids.append(source_id)
    _WATCHDOG.sample_now()
    if not source_ids:
        raise pytest.UsageError(
            "W2 probe found no source with a baseline target-gate refusal"
        )
    _emit_json_line(
        {
            "record_type": "parameter_ids",
            "node_ids": [
                f"test_w2_apparatus_gate_probe[{source_id}]"
                for source_id in source_ids
            ],
        }
    )
    metafunc.parametrize("source_id", source_ids, ids=source_ids)


def pytest_unconfigure(_config: Any) -> None:
    _WATCHDOG.stop()


def pytest_sessionstart(session: Any) -> None:
    workers = getattr(session.config.option, "numprocesses", None)
    if workers not in {None, 0, "0"}:
        raise pytest.UsageError("W2 source probe requires pytest -n 0")


def _openimcc_import_identity() -> dict[str, Any]:
    global _OPENIMCC_IMPORT_IDENTITY
    if _OPENIMCC_IMPORT_IDENTITY is not None:
        return _OPENIMCC_IMPORT_IDENTITY
    try:
        import openimcc
    except Exception as error:
        _OPENIMCC_IMPORT_IDENTITY = {
            "import_file": None,
            "source_tree_sha1": None,
            "import_error": f"{type(error).__name__}: {error}",
        }
        return _OPENIMCC_IMPORT_IDENTITY

    from pathlib import Path

    package_root = Path(openimcc.__file__).resolve().parent
    checksums = []
    for path in sorted(package_root.rglob("*.py")):
        relative = "./" + path.relative_to(package_root).as_posix()
        file_sha1 = hashlib.sha1(path.read_bytes()).hexdigest()
        checksums.append(f"{file_sha1}  {relative}\n")
    tree_sha1 = hashlib.sha1("".join(checksums).encode()).hexdigest()
    if tree_sha1[:12] != "308672269d6e":
        pytest.fail(
            "W2_OPENIMCC_OFF_PIN "
            + json.dumps(
                {
                    "import_file": openimcc.__file__,
                    "source_tree_sha1": tree_sha1,
                    "expected_prefix": "308672269d6e",
                },
                separators=(",", ":"),
            ),
            pytrace=False,
        )
    _OPENIMCC_IMPORT_IDENTITY = {
        "import_file": openimcc.__file__,
        "source_tree_sha1": tree_sha1,
        "import_error": None,
    }
    return _OPENIMCC_IMPORT_IDENTITY


def _prediction_stub(score: Any):
    from simulator.battery.enums import ExecutionState, RefusalReason

    def stub(engine: Any, observation: Any, **_kwargs: Any) -> Any:
        return score.EnginePrediction(
            engine=engine,
            channel=score.ENGINE_CHANNELS[engine],
            execution=score.Execution(state=ExecutionState.NOT_PROBED),
            refusal_reason=RefusalReason.UNSUPPORTED,
            refusal_detail={"reason": _GATE_ONLY_STUB_REASON},
            identity=observation.identity,
        )

    return stub


def _source_rows(
    context: Any, prepared: Any, source_id: str, score: Any
) -> tuple[tuple[Any, ...], dict[str, Any], dict[str, Any]]:
    from simulator.battery.compilation_tier import _iter_compilation_series_cells

    parents = tuple(
        observation
        for observation in prepared.refs
        if observation.source_id == source_id
        and _target_rail(observation, score) in _TARGET_RAILS
    )
    parent_by_point: dict[str, Any] = {}
    point_by_id: dict[str, Any] = {}
    for parent in parents:
        origin = context.origins.get(parent.observation_id)
        for point in _iter_compilation_series_cells(parent, origin):
            if _target_rail(point, score) not in _TARGET_RAILS:
                continue
            parent_by_point[point.observation_id] = parent
            point_by_id[point.observation_id] = point
    return parents, parent_by_point, point_by_id


def _baseline_for_source(source_id: str) -> dict[str, Any] | None:
    context, prepared, score = _shared_inputs()
    engines = score.engines_from_names(_TARGET_ENGINE_NAMES)
    parents, parent_by_point, point_by_id = _source_rows(
        context, prepared, source_id, score
    )
    if not parents or not point_by_id:
        return None

    baseline_gate_outcomes: dict[str, Any] = {}
    baseline_by_engine: dict[str, dict[str, str]] = defaultdict(dict)
    baseline_run_validity = score.run_validity_gates

    def capture_baseline_gates(experiment: Any, observation: Any, **kwargs: Any):
        outcome = baseline_run_validity(experiment, observation, **kwargs)
        if observation is not None:
            baseline_gate_outcomes[observation.observation_id] = outcome
        return outcome

    patch = pytest.MonkeyPatch()
    try:
        patch.setattr(score, "predict_with_engine", _prediction_stub(score))
        patch.setattr(score, "run_validity_gates", capture_baseline_gates)
        for engine in engines:
            _WATCHDOG.set_stage(f"green_gate_only_baseline:{engine.value}")
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                residuals, candidates, decisions = score._score_store_with_decisions(
                    context,
                    _prepared=prepared,
                    _refs=parents,
                    _engine_set=(engine,),
                )
            for residual in residuals:
                if residual.refusal is None:
                    continue
                reason = residual.refusal.reason.value
                if reason not in _TARGET_REASONS:
                    continue
                outcome = baseline_gate_outcomes.get(residual.reference)
                if outcome is None or outcome.passed or outcome.reason is None:
                    continue
                if outcome.reason.value != reason:
                    continue
                baseline_by_engine[engine.value][residual.reference] = reason
            del residuals, candidates, decisions
            gc.collect()
            _WATCHDOG.sample_now()
    finally:
        patch.undo()

    distinct_by_reason: dict[str, set[str]] = defaultdict(set)
    baseline_reasons_by_row: dict[str, set[str]] = defaultdict(set)
    for rows in baseline_by_engine.values():
        for observation_id, reason in rows.items():
            distinct_by_reason[reason].add(observation_id)
            baseline_reasons_by_row[observation_id].add(reason)
    if not baseline_reasons_by_row:
        return None

    baseline_check_names = {
        observation_id: [
            {"name": check.name, "passed": check.passed}
            for check in outcome.checks
            if not check.passed
        ]
        for observation_id, outcome in baseline_gate_outcomes.items()
        if observation_id in baseline_reasons_by_row
    }
    if any(
        observation_id not in parent_by_point
        for observation_id in baseline_reasons_by_row
    ):
        raise AssertionError("baseline refusal lacks its prepared source point")
    return {
        "rows_by_engine": dict(baseline_by_engine),
        "distinct_gate_refusals": {
            reason: len(distinct_by_reason[reason])
            for reason in sorted(_TARGET_REASONS)
        },
        "failed_checks": baseline_check_names,
    }


def _counterfactual_outcome(
    outcome: Any,
    observation: Any,
    target_ids: set[str],
    converted_checks: dict[str, set[str]],
    score: Any,
) -> Any:
    if (
        observation is None
        or observation.observation_id not in target_ids
        or outcome.passed
        or outcome.reason is None
        or outcome.reason.value not in _TARGET_REASONS
    ):
        return outcome
    converted = tuple(
        score.GateCheck(check.name, True, check.detail)
        if not check.passed
        else check
        for check in outcome.checks
    )
    converted_checks[observation.observation_id].update(
        check.name for check in outcome.checks if not check.passed
    )
    return score.GateOutcome(passed=True, checks=converted)


def _result_json(residual: Any) -> dict[str, Any]:
    numeric = residual.numeric
    refusal = residual.refusal
    detail = None if refusal is None else refusal.detail
    return {
        "status": residual.status.value,
        "numeric": None
        if numeric is None
        else {
            "value": str(numeric.value),
            "unit": numeric.unit,
            "operation": numeric.operation.value,
            "verdict": numeric.verdict,
        },
        "next_refusal_reason": None if refusal is None else refusal.reason.value,
        "next_refusal_detail": detail,
        "next_missing_input": (
            detail.get("missing_input") if isinstance(detail, Mapping) else None
        ),
    }


def _emit_json_line(payload: dict[str, Any]) -> None:
    encoded = json.dumps(payload, separators=(",", ":"), default=str) + "\n"
    os.write(1, encoded.encode())


def test_w2_apparatus_gate_probe(
    source_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery import validity
    from simulator.battery.enums import Authority, NoticeKind
    from simulator.battery.records import Notice

    _WATCHDOG.set_source(source_id)
    _WATCHDOG.set_stage("source_filter")
    context, prepared, score = _shared_inputs()
    engines = score.engines_from_names(_TARGET_ENGINE_NAMES)
    parents, parent_by_point, point_by_id = _source_rows(
        context, prepared, source_id, score
    )
    baseline = _BASELINE_BY_SOURCE[source_id]
    baseline_by_engine = baseline["rows_by_engine"]
    baseline_counts = baseline["distinct_gate_refusals"]
    baseline_check_names = baseline["failed_checks"]
    baseline_reasons_by_row: dict[str, set[str]] = defaultdict(set)
    for rows in baseline_by_engine.values():
        for observation_id, reason in rows.items():
            baseline_reasons_by_row[observation_id].add(reason)

    _WATCHDOG.sample_now()
    openimcc_identity = _openimcc_import_identity()
    for engine in engines:
        baseline_rows = baseline_by_engine.get(engine.value, {})
        if not baseline_rows:
            continue
        target_ids = set(baseline_rows)
        target_parent_ids = {parent_by_point[row].observation_id for row in target_ids}
        target_parents = tuple(
            parent for parent in parents if parent.observation_id in target_parent_ids
        )
        converted_checks: dict[str, set[str]] = defaultdict(set)
        counterfactual_gate_outcomes: dict[str, Any] = {}
        original_underdetermined = validity.underdetermined_apparatus
        original_effusion_regime = validity.effusion_regime_unverified
        original_gate_notices = score._unverified_apparatus_notices
        original_run_validity = score.run_validity_gates

        def convert_gate(outcome: Any, observation: Any) -> Any:
            return _counterfactual_outcome(
                outcome, observation, target_ids, converted_checks, score
            )

        def counterfactual_underdetermined(
            experiment: Any, quantity: Any, *, observation: Any = None
        ) -> Any:
            outcome = original_underdetermined(
                experiment, quantity, observation=observation
            )
            return convert_gate(outcome, observation)

        def counterfactual_effusion_regime(
            experiment: Any,
            quantity: Any,
            *,
            observation: Any = None,
            point_observations: Any = (),
        ) -> Any:
            outcome = original_effusion_regime(
                experiment,
                quantity,
                observation=observation,
                point_observations=point_observations,
            )
            return convert_gate(outcome, observation)

        def counterfactual_run_validity(
            experiment: Any, observation: Any, **kwargs: Any
        ) -> Any:
            outcome = original_run_validity(experiment, observation, **kwargs)
            if observation is not None:
                counterfactual_gate_outcomes[observation.observation_id] = outcome
            return outcome

        def counterfactual_gate_notice(
            reference: Any, experiment: Any, gates: Any
        ) -> tuple[Any, ...]:
            if reference.observation_id not in target_ids:
                return original_gate_notices(reference, experiment, gates)
            if not gates.passed:
                # Preserve any later, non-target validity refusal.
                return ()
            existing = original_gate_notices(reference, experiment, gates)
            identity = reference.identity
            quantity = score.quantity_token(identity)
            if quantity is None:
                return existing
            original_reasons = ",".join(
                sorted(baseline_reasons_by_row[reference.observation_id])
            )
            notice_prefix = (
                "method_unknown"
                if original_reasons == "method_unknown"
                else "apparatus_unverified"
            )
            notice = Notice(
                kind=NoticeKind.UNVERIFIED_APPARATUS,
                affected_quantities=(quantity,),
                reason=(
                    f"{notice_prefix}: predict_and_flag default={_DEFAULT_DESCRIPTION}; "
                    f"original_reason={original_reasons}"
                ),
                origin=reference.observation_id,
                authority=Authority.EXTRAPOLATED,
            )
            return (*existing, notice)

        patch_context = monkeypatch.context()
        with patch_context as patch:
            patch.setattr(
                validity, "underdetermined_apparatus", counterfactual_underdetermined
            )
            patch.setattr(
                validity, "effusion_regime_unverified", counterfactual_effusion_regime
            )
            patch.setattr(score, "run_validity_gates", counterfactual_run_validity)
            patch.setattr(
                score, "_unverified_apparatus_notices", counterfactual_gate_notice
            )
            _WATCHDOG.set_stage(f"counterfactual:{engine.value}")
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                residuals, candidates, decisions = score._score_store_with_decisions(
                    context,
                    _prepared=prepared,
                    _refs=target_parents,
                    _engine_set=(engine,),
                )
            counterfactual_by_row = {
                residual.reference: residual
                for residual in residuals
                if residual.reference in target_ids
            }
            for observation_id, baseline_reason in sorted(baseline_rows.items()):
                residual = counterfactual_by_row.get(observation_id)
                payload: dict[str, Any] = {
                    "record_type": "gate_counterfactual_row",
                    "source_id": source_id,
                    "observation_id": observation_id,
                    "rail": _target_rail(point_by_id[observation_id], score),
                    "engine": engine.value,
                    "baseline_gate_refusal": baseline_reason,
                    "baseline_distinct_gate_refusals_for_source": baseline_counts,
                    "probe_default": {
                        "name": "engine_native_input_path_on_unchanged_row",
                        "description": _DEFAULT_DESCRIPTION,
                        "inferred_apparatus_values": [],
                    },
                    "openimcc_import": openimcc_identity,
                    "baseline_failed_checks": baseline_check_names.get(
                        observation_id, []
                    ),
                    "counterfactual_converted_checks": sorted(
                        converted_checks.get(observation_id, set())
                    ),
                    "watchdog": _WATCHDOG.snapshot(),
                }
                if residual is None:
                    payload.update(
                        {
                            "counterfactual_status": "refused",
                            "numeric": None,
                            "next_refusal_reason": "no_counterfactual_residual",
                            "next_refusal_detail": None,
                            "next_missing_input": None,
                        }
                    )
                    _emit_json_line(payload)
                    pytest.fail(
                        "W2_NO_COUNTERFACTUAL_RESIDUAL "
                        + json.dumps(payload, separators=(",", ":"), default=str),
                        pytrace=False,
                    )
                else:
                    result = _result_json(residual)
                    payload.update(
                        {
                            "counterfactual_status": result["status"],
                            "numeric": result["numeric"],
                            "next_refusal_reason": result["next_refusal_reason"],
                            "next_refusal_detail": result["next_refusal_detail"],
                            "next_missing_input": result["next_missing_input"],
                            "notices": [
                                {
                                    "kind": notice.kind.value,
                                    "reason": notice.reason,
                                    "authority": None
                                    if notice.authority is None
                                    else notice.authority.value,
                                }
                                for notice in residual.notices
                                if notice.kind is NoticeKind.UNVERIFIED_APPARATUS
                            ],
                            "counterfactual_failed_checks": [
                                {"name": check.name, "passed": check.passed}
                                for check in counterfactual_gate_outcomes.get(
                                    observation_id, ()
                                ).checks
                                if not check.passed
                            ]
                            if observation_id in counterfactual_gate_outcomes
                            else [],
                        }
                    )
                _emit_json_line(payload)
            del residuals, candidates, decisions, counterfactual_by_row
            gc.collect()
            _WATCHDOG.sample_now()
    _WATCHDOG.finish_source_phase()
