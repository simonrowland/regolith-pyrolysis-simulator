from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from enum import Enum
import json
import math
import multiprocessing
import queue
import sqlite3
import threading
import time
from types import MappingProxyType, SimpleNamespace

import pytest
import numpy as np

from simulator.corpus_version import (
    current_corpus_version,
    interoperable_corpus_versions,
)
from simulator.chemistry.kernel.dto import DEGRADING_INTENT_RESULT_STATUSES
from simulator.backend_names import (
    ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
    LEGACY_ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
)
from simulator.diagnostics import wall_deposit_sticking_authority_status
from simulator.fidelity_vocabulary import FidelityVocabularyTranslationError, LabelSource
from simulator.optimize.evalspec import EvalSpec, cache_key, current_code_version
from simulator.optimize.evaluate import FailureCategory, RunReference, ScoredResult
from simulator.optimize.objective import (
    ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC,
    ObjectiveValue,
    ObjectiveVector,
)
from simulator.optimize.physics import GateMargin, PhysicsConstraintSet, ThresholdSpec
from simulator.optimize.result_scope import result_scope_payload, selector_where
from simulator.optimize.results_store import (
    ResultStore,
    ResultStoreSchemaError,
    ResultStoreWriteLock,
    ResultStoreWriteLockTimeout,
    ResultStoreWriteRejected,
    SCHEMA_VERSION,
    _deserialize_margins,
    _decode_result_payload,
    _encode_result_payload,
    _serialize_objectives,
    _serialize_margins,
    grounded_result_feasible,
    reground_scored_result,
)
from web.routes import _coating_readout

# Thread-rendezvous guards throughout this module: these bound a HANG, they do
# not assert a latency. Any test that means to claim "within N seconds" should
# use its own explicit figure and say so, rather than borrowing this one.
_RENDEZVOUS_TIMEOUT_S = 30.0


# Keep these module-scoped: legacy _jsonable stores str(value), including __qualname__.
class PayloadEnum(Enum):
    COATING = "coating"


@dataclass
class PayloadData:
    count: int


class GeneratorLike:
    def __iter__(self):
        yield from (1, 2)

    def __str__(self) -> str:
        return "generator-like(1, 2)"


def _base_spec(**overrides: object) -> EvalSpec:
    data = {
        "recipe_id": "recipe-id",
        "feedstock_recipe_digest": "feedstock-recipe-digest",
        "feedstock_id": "lunar_mare_low_ti",
        "profile_id": "oxygen-yield-v1",
        "fidelity": "fast",
        "code_version": current_code_version(),
        "data_digests": {
            "setpoints": "setpoints-digest",
            "feedstocks": "feedstock-digest",
            "foulant_thermo": "foulant-thermo-digest",
            "materials": "materials-digest",
            "vapor_pressures": "vapor-digest",
            "species_catalog": "species-catalog-digest",
            "profile": "profile-digest",
        },
        "chemistry_kernel": {
            "engine": "builtin",
            "allow_builtin_fallback": False,
            "pressure_Pa": 0.001,
        },
        "campaign": "C0",
        "hours": 24,
        "mass_kg": 1000.0,
        "additives_kg": {"CaO": 1.5},
        "track": "pyrolysis",
        "backend_name": "internal-analytical",
        "runtime_campaign_overrides": {"C0": {"hold_time_h": 1.0}},
    }
    data.update(overrides)
    return EvalSpec(**data)


def _margin(
    gate: str = "delivered_stream_purity",
    feasible: bool = True,
    *,
    margin: float | None = None,
    observed: float | None = None,
) -> GateMargin:
    return GateMargin(
        gate=gate,
        feasible=feasible,
        margin=margin if margin is not None else (0.25 if feasible else -0.25),
        threshold=ThresholdSpec(
            id=f"{gate}-threshold",
            value=0.95,
            units="fraction",
            source="profile",
            source_ref="test profile",
        ),
        observed=observed if observed is not None else (0.98 if feasible else 0.90),
        detail="test margin",
    )


def _coating_margin(
    *,
    feasible: bool,
    observed: float = 1.0,
    threshold: float = 10.0,
    status_payload: Mapping[str, object] | None = None,
) -> GateMargin:
    return GateMargin(
        gate="coating",
        feasible=feasible,
        margin=observed - threshold,
        threshold=ThresholdSpec(
            id="coating_min_campaigns_to_resinter",
            value=threshold,
            units="campaigns",
            source="profile",
            source_ref="test profile",
        ),
        observed=observed,
        detail="coating test margin",
        status_payload=status_payload or {},
    )


def _objectives(oxygen: float = 10.0, energy: float = 2.0) -> ObjectiveVector:
    return ObjectiveVector(
        (
            ObjectiveValue("oxygen_kg", "maximize", oxygen, "kg", ordinal=0),
            ObjectiveValue("energy_kWh", "minimize", energy, "kWh", ordinal=1),
        )
    )


def test_numeric_partial_objective_status_survives_result_serialization():
    excluded = [{
        "species": "Si",
        "account": "process.cleaned_melt",
        "reason": "missing LJ row",
        "upper_bound_kg": "unbounded",
    }]
    objectives = ObjectiveVector(
        (ObjectiveValue("metals_total_kg", "maximize", 8.5, "kg"),),
        evidence={
            "metals_total_kg": {
                "value_status": "partial",
                "availability_flag": {"status": "partial"},
                "excluded": excluded,
                "total_basis": "lower_bound",
            }
        },
    )

    serialized = _serialize_objectives(objectives)[0]

    assert serialized["value"] == 8.5
    assert serialized["value_status"] == "partial"
    assert serialized["evidence"]["excluded"] == excluded


def test_optimizer_coating_margin_serialization_matches_golden_json() -> None:
    status_payload = MappingProxyType({
        "coating_verdict": "violated",
        "coating_diagnostics": MappingProxyType({
            "upstream_hot_wall_findings": (
                MappingProxyType({
                    "hour": 1,
                    "segment": "hot",
                    "evidence": MappingProxyType({"excess": 0.1}),
                }),
            ),
        }),
        "refusal_diagnostic": MappingProxyType({
            "species": "SiO",
            "reasons": {"z", "a"},
        }),
    })
    serialized = json.dumps(
        _serialize_margins({
            "coating": _coating_margin(
                feasible=False,
                observed=0.75,
                threshold=1.0,
                status_payload=status_payload,
            ),
        }),
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )

    assert serialized == (
        '{"coating":{"authoritative":true,"detail":"coating test margin",'
        '"feasible":false,"gate":"coating","margin":-0.25,'
        '"observed":0.75,"output_status":"authoritative","status":"available",'
        '"status_payload":{"coating_diagnostics":{"upstream_hot_wall_findings":['
        '{"evidence":{"excess":0.1},"hour":1,"segment":"hot"}]},'
        '"coating_verdict":"violated","refusal_diagnostic":{"reasons":["a","z"],'
        '"species":"SiO"}},"threshold":{"id":"coating_min_campaigns_to_resinter",'
        '"source":"profile","source_ref":"test profile","tolerance":0.0,'
        '"units":"campaigns","value":1.0}}}'
    )


# Shape written by alphamelts._build_result: backend_name and engine_version
# on the same diagnostics mapping. The version is not an allowlist entry.
_HONEST_ADAPTER_ENGINE_VERSION = "petthermotools 1.2.3"


def _admissible_trace(payload: Mapping[str, object] | None = None) -> dict[str, object]:
    data = dict(payload or {})
    data.setdefault("backend_status", "ok")
    data.setdefault("backend_authoritative", True)
    data.setdefault("snapshots", [{"mass_balance_error_pct": 0.0}])
    return data


def _bind_honest_adapter_stamp(trace: dict[str, object], backend_name: str) -> None:
    existing = trace.get("backend_name")
    if isinstance(existing, str) and existing != backend_name:
        return
    diagnostics = trace.get("diagnostics")
    if not isinstance(diagnostics, dict):
        diagnostics = {}
    diagnostics.setdefault("backend_name", backend_name)
    diagnostics.setdefault("engine_version", _HONEST_ADAPTER_ENGINE_VERSION)
    trace["diagnostics"] = diagnostics
    trace.setdefault("backend_name", backend_name)
    trace.setdefault("engine_version", _HONEST_ADAPTER_ENGINE_VERSION)


def _scored(
    spec: EvalSpec,
    *,
    candidate_id: str = "candidate-a",
    oxygen: float = 10.0,
    energy: float = 2.0,
    objectives: ObjectiveVector | None = None,
    margins: Mapping[str, GateMargin] | None = None,
    result_blob: dict[str, object] | None = None,
    product_summary: Mapping[str, object] | None = None,
) -> ScoredResult:
    trace = _admissible_trace(
        result_blob or {"hours": [{"hour": 1, "oxygen_kg": oxygen}]}
    )
    evidence_class = (
        "internal-analytical"
        if trace.get("backend_status") == "diagnostic_stub"
        else "melts"
    )
    if (
        evidence_class == "melts"
        and trace.get("backend_status") in (None, "ok")
        and trace.get("backend_authoritative") is not False
    ):
        _bind_honest_adapter_stamp(trace, "alphamelts")
    return ScoredResult(
        candidate_id=candidate_id,
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=objectives or _objectives(oxygen, energy),
        feasibility_margins=margins or {"delivered_stream_purity": _margin()},
        failing_gates=(),
        run_reference=RunReference(
            status="ok",
            trace=trace,
            product_summary={
                "backend_name": "alphamelts",
                **dict(product_summary or {"oxygen_kg": oxygen}),
            },
            evidence_class=evidence_class,
        ),
        notes=("stored",),
    )


def _analytical_scored(
    spec: EvalSpec,
    *,
    trace_overrides: Mapping[str, object] | None = None,
    product_summary_overrides: Mapping[str, object] | None = None,
) -> ScoredResult:
    trace = {
        "backend_name": ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        "backend_status": "diagnostic_stub",
        "backend_authoritative": False,
        "evidence_class": ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        "certification_allowed": False,
        "snapshots": [{"mass_balance_error_pct": 0.0}],
        **dict(trace_overrides or {}),
    }
    product_summary = {
        "backend_name": ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        "oxygen_kg": 10.0,
        "mass_closure": {"status": "closed", "mass_balance_error_pct": 0.0},
        **dict(product_summary_overrides or {}),
    }
    return _scored(spec, result_blob=trace, product_summary=product_summary)


def _eval_spec_payload(spec: EvalSpec) -> dict[str, object]:
    return {field.name: _plain(getattr(spec, field.name)) for field in fields(EvalSpec)}


def _plain(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def _process_store_writer(
    db_path: str,
    spec_payload: dict[str, object],
    start: multiprocessing.synchronize.Event,
    errors: multiprocessing.queues.Queue,
    offset: int,
    count: int,
) -> None:
    try:
        spec = EvalSpec(**spec_payload)
        store = ResultStore(
            db_path,
            current_code_version=spec.code_version,
            current_data_digests=spec.data_digests,
            busy_timeout_ms=10000,
        )
        start.wait(10)
        for idx in range(count):
            recipe_idx = offset + idx
            next_spec = replace(spec, recipe_id=f"process-{recipe_idx}")
            store.store(
                next_spec,
                _scored(
                    next_spec,
                    candidate_id=f"process-{recipe_idx}",
                    oxygen=float(recipe_idx),
                ),
                created_at=f"tp{recipe_idx}",
            )
    except BaseException as exc:  # pragma: no cover - asserted in parent process
        errors.put(repr(exc))


def _process_store_reader(
    db_path: str,
    spec_payload: dict[str, object],
    start: multiprocessing.synchronize.Event,
    errors: multiprocessing.queues.Queue,
    iterations: int,
) -> None:
    try:
        spec = EvalSpec(**spec_payload)
        store = ResultStore(
            db_path,
            current_code_version=spec.code_version,
            current_data_digests=spec.data_digests,
            busy_timeout_ms=10000,
        )
        start.wait(10)
        for _ in range(iterations):
            store.query(spec.feedstock_id, profile_id=spec.profile_id, fidelity=spec.fidelity)
    except BaseException as exc:  # pragma: no cover - asserted in parent process
        errors.put(repr(exc))


def _process_same_key_store_writer(
    db_path: str,
    spec_payload: dict[str, object],
    start: multiprocessing.synchronize.Event,
    errors: multiprocessing.queues.Queue,
    candidate_id: str,
    oxygen: float,
    delay_s: float,
) -> None:
    try:
        spec = EvalSpec(**spec_payload)
        store = ResultStore(
            db_path,
            current_code_version=spec.code_version,
            current_data_digests=spec.data_digests,
            busy_timeout_ms=10000,
        )
        start.wait(10)
        time.sleep(delay_s)
        store.store(
            spec,
            _scored(spec, candidate_id=candidate_id, oxygen=oxygen),
            created_at=candidate_id,
        )
    except BaseException as exc:  # pragma: no cover - asserted in parent process
        errors.put(repr(exc))


def _infeasible(spec: EvalSpec) -> ScoredResult:
    return ScoredResult(
        candidate_id="candidate-bad",
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=False,
        failure_category=FailureCategory.INFEASIBLE_RECIPE,
        feasibility_margins={"delivered_stream_purity": _margin(feasible=False)},
        failing_gates=("delivered_stream_purity",),
        run_reference=RunReference(
            status="ok",
            trace=_admissible_trace({"hours": [{"hour": 1, "oxygen_kg": 0.0}]}),
            product_summary={"oxygen_kg": 0.0},
        ),
    )


def _artifact_copy(scored: ScoredResult, **overrides: object) -> object:
    data = {
        "candidate_id": scored.candidate_id,
        "eval_spec": scored.eval_spec,
        "cache_key": scored.cache_key,
        "feasible": scored.feasible,
        "failure_category": scored.failure_category,
        "objectives": scored.objectives,
        "feasibility_margins": scored.feasibility_margins,
        "failing_gates": scored.failing_gates,
        "run_reference": scored.run_reference,
        "notes": scored.notes,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def test_round_trip_lossless_lookup(tmp_path) -> None:
    spec = _base_spec()
    scored = _scored(
        spec,
        result_blob={"backend_status": "ok", "hours": [{"hour": 1}], "status": "ok"},
        product_summary={
            "oxygen_kg": 10.0,
            "wall_deposit_kg": {},
            "glass_kg": None,
            "glass_status": "unavailable",
            "glass_status_reason": "stage_3_missing",
        },
    )
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )

    store.store(spec, scored, created_at="2026-05-31T00:00:00Z")

    loaded = store.lookup(spec)
    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        row = conn.execute(
            "SELECT corpus_version FROM results WHERE cache_key = ?",
            (cache_key(spec),),
        ).fetchone()
    assert loaded == scored
    assert loaded is not None
    assert row[0] == current_corpus_version()
    assert loaded.run_reference is not None
    assert loaded.run_reference.trace == {
        "backend_status": "ok",
        "backend_authoritative": True,
        "backend_name": "alphamelts",
        "engine_version": _HONEST_ADAPTER_ENGINE_VERSION,
        "diagnostics": {
            "backend_name": "alphamelts",
            "engine_version": _HONEST_ADAPTER_ENGINE_VERSION,
        },
        "hours": [{"hour": 1}],
        "snapshots": [{"mass_balance_error_pct": 0.0}],
        "status": "ok",
    }
    assert loaded.run_reference.product_summary == {
        "backend_name": "alphamelts",
        "oxygen_kg": 10.0,
        "wall_deposit_kg": {},
        "glass_kg": None,
        "glass_status": "unavailable",
        "glass_status_reason": "stage_3_missing",
    }


def test_coating_warning_flag_shared_payloads_round_trip(tmp_path) -> None:
    spec = _base_spec()
    authority = {
        "carrier_authority": {
            f"species-{index}": {"status": "status_bearing", "detail": "wall evidence" * 20}
            for index in range(40)
        },
        "extrapolations": [{"temperature_C": 1200.0 + index} for index in range(40)],
    }
    flags = {"status": "status_bearing", "codes": ["wall_evidence_pending"]}
    warning_flags = [
        {
            "reason": "upstream_hot_wall_refused",
            "authority": authority,
            "flags": flags,
            "finding": {"segment": f"segment-{index}", "species": "SiO"},
        }
        for index in range(4)
    ]
    status_payload = {
        "coating_verdict": "clear",
        "coating_diagnostics": {"upstream_hot_wall_findings": []},
        "coating_warning_flags": warning_flags,
    }
    scored = _scored(
        spec,
        margins={
            "coating": _coating_margin(
                feasible=True,
                observed=11.0,
                threshold=10.0,
                status_payload=status_payload,
            )
        },
    )
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )

    store.store(spec, scored, created_at="2026-11-17T00:00:00Z")
    loaded = store.lookup(spec)

    assert loaded is not None
    assert loaded.feasibility_margins["coating"].status_payload == status_payload
    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        row = conn.execute(
            "SELECT feasibility_margins, result_blob FROM results WHERE cache_key = ?",
            (cache_key(spec),),
        ).fetchone()
    stored_margins = json.loads(row[0])
    stored_flags = stored_margins["coating"]["status_payload"]["coating_warning_flags"]
    envelope = json.loads(row[1])["__optimizer_result_store_envelope_v1__"]
    assert len(envelope["shared_status_payloads"]) == 2
    assert all(
        set(flag["authority"]) == {"__optimizer_result_store_ref_v1__"}
        and set(flag["flags"]) == {"__optimizer_result_store_ref_v1__"}
        for flag in stored_flags
    )
    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        conn.execute(
            "UPDATE results SET result_blob = ? WHERE cache_key = ?",
            (
                json.dumps({
                    "__optimizer_result_store_envelope_v1__": {
                        "trace": envelope["trace"],
                        "shared_status_payloads": {},
                    }
                }),
                cache_key(spec),
            ),
        )
    with pytest.raises(ResultStoreSchemaError, match="shared coating payload is missing"):
        store.lookup(spec)


def test_shared_coating_record_codec_work_scales_with_distinct_trees(monkeypatch) -> None:
    """One large shared tree is copied, encoded, and validated once per row."""
    import simulator.optimize.physics as physics_module
    import simulator.optimize.results_store as results_store_module

    warning_count = 500
    authority_source = {
        "code": "synthetic-authority",
        "output_status": "status_bearing",
        "large_evidence": "x" * 200_000,
    }
    plain_source_calls = 0
    plain_shared_calls = 0
    shared_authority_ref = []
    original_plain_value = physics_module._plain_value

    def count_plain_source(value, memo=None):
        nonlocal plain_source_calls, plain_shared_calls
        if value is authority_source:
            plain_source_calls += 1
        if shared_authority_ref and value is shared_authority_ref[0]:
            plain_shared_calls += 1
        return original_plain_value(value, memo)

    monkeypatch.setattr(physics_module, "_plain_value", count_plain_source)
    source_cache = {}
    shared_authority, shared_flags = physics_module._coating_authority_values(
        authority_source,
        shared_cache=source_cache,
    )
    cached_authority, cached_flags = physics_module._coating_authority_values(
        authority_source,
        shared_cache=source_cache,
    )
    shared_authority_ref.append(shared_authority)
    assert cached_authority is shared_authority
    assert cached_flags is shared_flags
    warnings = physics_module._unique_coating_records([
        physics_module._coating_reason_record(
            "synthetic-warning",
            authority=shared_authority,
            authority_flags=shared_flags,
            record_number=index,
        )
        for index in range(warning_count)
    ])
    reasons = physics_module._unique_coating_records([
        physics_module._coating_reason_record(
            "synthetic-violation",
            authority=shared_authority,
            authority_flags=shared_flags,
            record_number=index,
        )
        for index in range(warning_count)
    ])
    margin = GateMargin(
        gate="coating",
        feasible=False,
        margin=-1.0,
        threshold=ThresholdSpec(
            id="coating",
            value=1.0,
            units="campaigns",
            source="test",
            source_ref="synthetic",
        ),
        observed=2.0,
        detail="synthetic shared coating records",
        status_payload={
            "coating_verdict": "violated",
            "coating_warning_flags": warnings,
            "coating_violation_reasons": reasons,
        },
    )
    assert plain_source_calls == 1
    assert plain_shared_calls == 0
    assert len(margin.status_payload["coating_warning_flags"]) == warning_count
    assert len(margin.status_payload["coating_violation_reasons"]) == warning_count
    assert all(
        record["authority"] is shared_authority
        and record["flags"] is shared_flags
        for record in margin.status_payload["coating_warning_flags"]
        + margin.status_payload["coating_violation_reasons"]
    )

    original_jsonable = results_store_module._jsonable
    original_json_dump = results_store_module._json_dump
    original_sha256 = results_store_module.hashlib.sha256
    stage = "encode"
    source_convert_calls = 0
    source_hash_calls = 0
    decoded_convert_calls = 0
    decoded_hash_calls = 0
    decoded_shared_source = None
    authority_hash_bytes = original_json_dump(
        original_jsonable(shared_authority)
    ).encode()

    def count_jsonable(value):
        nonlocal source_convert_calls, decoded_convert_calls
        if stage == "encode" and value is shared_authority:
            source_convert_calls += 1
        if stage == "decode" and value is decoded_shared_source:
            decoded_convert_calls += 1
        return original_jsonable(value)

    def count_sha256(data=b"", *args, **kwargs):
        nonlocal source_hash_calls, decoded_hash_calls
        if data == authority_hash_bytes:
            if stage == "encode":
                source_hash_calls += 1
            else:
                decoded_hash_calls += 1
        return original_sha256(data, *args, **kwargs)

    monkeypatch.setattr(results_store_module, "_jsonable", count_jsonable)
    monkeypatch.setattr(results_store_module.hashlib, "sha256", count_sha256)
    serialized_margins, result_blob = _encode_result_payload(
        {"coating": margin},
        {"trace_marker": "synthetic-work-guard"},
    )
    assert source_convert_calls == 1
    assert source_hash_calls == 1

    stored_margins = json.loads(json.dumps(serialized_margins))
    stored_blob = json.loads(json.dumps(result_blob))
    projected_bytes = len(json.dumps(stored_margins).encode()) + len(
        json.dumps(stored_blob).encode()
    )
    # One 200 KB authority plus 1,000 small records/references stays below
    # 1 MB; inline repetition would exceed 100 MB (500 x 200 KB).
    assert projected_bytes < 1_000_000
    envelope = stored_blob["__optimizer_result_store_envelope_v1__"]
    authority_reference = stored_margins["coating"]["status_payload"][
        "coating_warning_flags"
    ][0]["authority"]["__optimizer_result_store_ref_v1__"]
    decoded_shared_source = envelope["shared_status_payloads"][authority_reference]
    authority_hash_bytes = original_json_dump(decoded_shared_source).encode()
    stage = "decode"

    decoded, _trace = _decode_result_payload(stored_margins, stored_blob)
    assert decoded_convert_calls == 1
    assert decoded_hash_calls == 1
    decoded_records = (
        decoded["coating"].status_payload["coating_warning_flags"]
        + decoded["coating"].status_payload["coating_violation_reasons"]
    )
    assert all(record["authority"] is decoded_records[0]["authority"] for record in decoded_records)
    assert all(record["flags"] is decoded_records[0]["flags"] for record in decoded_records)
    assert plain_source_calls == 1


def test_result_payload_round_trip_preserves_legacy_jsonable_identity() -> None:
    payload = {
        "coating_verdict": "clear",
        "identity_payload": {
            "range": range(2),
            "generator_like": GeneratorLike(),
            "numpy_array": np.array([1, 2]),
            "numpy_scalar": np.int64(7),
            "set": {"z", "a"},
            "enum": PayloadEnum.COATING,
            "dataclass": PayloadData(count=2),
            "nan": float("nan"),
            "positive_infinity": float("inf"),
            "negative_infinity": float("-inf"),
            "negative_zero": -0.0,
            "boolean": True,
        },
    }
    margin = _coating_margin(
        feasible=True,
        observed=2.0,
        threshold=1.0,
        status_payload=payload,
    )
    margins, result_blob = _encode_result_payload(
        {"coating": margin},
        {"trace_marker": "legacy-compatible"},
    )
    stored_margins = json.loads(json.dumps(margins, allow_nan=False))
    stored_blob = json.loads(json.dumps(result_blob, allow_nan=False))
    decoded, decoded_blob = _decode_result_payload(stored_margins, stored_blob)

    decoded_payload = decoded["coating"].status_payload
    assert decoded_payload == {
        "coating_verdict": "clear",
        "identity_payload": {
            "range": "range(0, 2)",
            "generator_like": "generator-like(1, 2)",
            "numpy_array": "[1 2]",
            "numpy_scalar": "7",
            "set": ["a", "z"],
            "enum": "PayloadEnum.COATING",
            "dataclass": "PayloadData(count=2)",
            "nan": "nan",
            "positive_infinity": "inf",
            "negative_infinity": "-inf",
            "negative_zero": -0.0,
            "boolean": True,
        },
    }
    assert math.copysign(
        1.0, decoded_payload["identity_payload"]["negative_zero"]
    ) == -1.0
    assert decoded_blob == {"trace_marker": "legacy-compatible"}


def test_result_payload_decoder_refuses_malformed_shared_reference() -> None:
    authority = {"source": "wall saturation"}
    flags = {"output_status": "status_bearing"}
    margin = _coating_margin(
        feasible=True,
        observed=2.0,
        threshold=1.0,
        status_payload={
            "coating_verdict": "clear",
            "coating_warning_flags": [
                {"reason": "first", "authority": authority, "flags": flags},
                {"reason": "second", "authority": authority, "flags": flags},
            ],
        },
    )
    margins, result_blob = _encode_result_payload(
        {"coating": margin},
        {"trace_marker": "test"},
    )
    margins["coating"]["status_payload"]["coating_warning_flags"][0][
        "authority"
    ]["unexpected"] = "malformed"

    with pytest.raises(ResultStoreSchemaError, match="reference is malformed"):
        _decode_result_payload(margins, result_blob)


def test_lookup_preserves_finite_objectives_on_infeasible_rows(tmp_path) -> None:
    spec = _base_spec()
    objectives = _objectives(oxygen=3.5, energy=8.25)
    scored = replace(_infeasible(spec), objectives=objectives)
    store = ResultStore(tmp_path / "infeasible-objectives.sqlite")

    store.store(spec, scored, created_at="2026-09-30T00:00:00Z")

    cached = store.lookup(spec)
    assert cached is not None
    assert cached.feasible is False
    assert cached.objectives == objectives


def test_regrounding_preserves_finite_objectives_when_it_flips_to_infeasible() -> None:
    spec = _base_spec()
    objectives = _objectives(oxygen=4.0, energy=7.0)
    scored = replace(
        _scored(spec, objectives=objectives),
        feasibility_margins={"delivered_stream_purity": _margin(feasible=False)},
    )

    regrounded = reground_scored_result(scored)

    assert regrounded.feasible is False
    assert regrounded.objectives == objectives


def test_thermoengine_version_identity_is_optimizer_key_neutral(
    tmp_path,
) -> None:
    pre_fix = _base_spec(backend_name="thermoengine")
    identity = "thermoengine MELTS test (adapter=regolith-thermoengine-v2)"
    post_fix = replace(pre_fix, resolved_engine_identity=identity)
    identical_post_fix = replace(pre_fix, resolved_engine_identity=identity)

    def scored(spec: EvalSpec, candidate_id: str) -> ScoredResult:
        return _scored(spec, candidate_id=candidate_id)

    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=pre_fix.code_version,
        current_data_digests=pre_fix.data_digests,
    )
    store.store(
        pre_fix,
        scored(pre_fix, "pre-fix"),
        created_at="2026-07-19T00:00:00Z",
    )

    assert cache_key(post_fix) == cache_key(pre_fix)
    assert store.lookup(post_fix) is not None

    store.store(
        post_fix,
        scored(post_fix, "post-fix"),
        created_at="2026-07-19T00:01:00Z",
    )
    loaded = store.lookup(identical_post_fix)
    assert loaded is not None
    assert loaded.eval_spec == post_fix
    assert loaded.eval_spec.resolved_engine_identity == identity
    assert cache_key(identical_post_fix) == cache_key(post_fix)


def test_interpolation_diagnostics_do_not_change_result_store_row_key(tmp_path) -> None:
    spec = _base_spec()
    expected_key = cache_key(spec)
    scored = _scored(
        spec,
        result_blob={
            "hours": [{"hour": 1, "oxygen_kg": 10.0}],
            "interpolation_feasibility_verdict": {
                "schema_version": "interpolation_feasibility_verdict.v1",
                "verdict": "indeterminate",
                "diagnostic_only": True,
            },
            "reduced_real_cache": {
                "interpolation_uncertainty_ranked_table_drain": {
                    "schema_version": "interpolation_uncertainty_ranked_tables.v1",
                    "selected": [{"point_id": "a", "uncertainty": {"large": "blob"}}],
                }
            },
        },
    )
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )

    store.store(spec, scored, created_at="2026-07-06T00:00:00Z")

    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        rows = conn.execute("SELECT cache_key FROM results").fetchall()
    assert [row[0] for row in rows] == [expected_key]
    assert store.fetch(expected_key).cache_key == expected_key


def test_objective_evidence_round_trips_without_changing_result_store_key(tmp_path) -> None:
    metric = "sso2_pn2_fe_drain_silica"
    spec = _base_spec(profile_id="sso2-owner")
    expected_key = cache_key(spec)
    evidence = {
        "reader": metric,
        "status": "missing_fe_tap_evidence",
        "status_reason": "Fe tap evidence is missing",
        "consumed_fields": (
            "delivered_stream_purity.margin",
            "fe_tap.Fe_kg",
        ),
        "evidence": {
            "certified_sso_r_surface": {
                "dose_species": "Na",
                "pN2_mbar": 99.99,
            }
        },
    }
    objectives = ObjectiveVector(
        (ObjectiveValue(metric, "maximize", 0.0, "score_0_1", ordinal=0),),
        evidence={metric: evidence},
    )
    scored = _scored(
        spec,
        objectives=objectives,
        result_blob={"backend_status": "ok", "hours": [{"hour": 1}], "status": "ok"},
    )
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )

    store.store(spec, scored, created_at="2026-07-06T00:00:00Z")

    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        row = conn.execute(
            "SELECT cache_key, objectives FROM results WHERE cache_key = ?",
            (expected_key,),
        ).fetchone()
        scalar_row = conn.execute(
            "SELECT metric, value FROM objective_values WHERE cache_key = ?",
            (expected_key,),
        ).fetchone()
    payload = json.loads(row[1])
    loaded = store.fetch(expected_key)

    assert row[0] == expected_key
    assert scalar_row == (metric, 0.0)
    assert payload[0]["evidence_schema_version"] == 1
    assert payload[0]["evidence"]["status"] == "missing_fe_tap_evidence"
    assert payload[0]["evidence"]["consumed_fields"] == [
        "delivered_stream_purity.margin",
        "fe_tap.Fe_kg",
    ]
    assert loaded is not None
    assert loaded.cache_key == expected_key
    assert loaded.objectives is not None
    loaded_evidence = loaded.objectives.evidence[metric]
    assert loaded_evidence["status_reason"] == "Fe tap evidence is missing"
    assert loaded_evidence["evidence"]["certified_sso_r_surface"]["dose_species"] == "Na"


def test_objective_evidence_json_stringifies_none_and_nonfinite_values(tmp_path) -> None:
    metric = "sso2_pn2_fe_drain_silica"
    spec = _base_spec(profile_id="sso2-nonfinite")
    expected_key = cache_key(spec)
    objectives = ObjectiveVector(
        (ObjectiveValue(metric, "maximize", 0.0, "score_0_1", ordinal=0),),
        evidence={
            metric: {
                "reader": metric,
                "status": "available",
                "score_components": {
                    "none_value": None,
                    "nan_value": math.nan,
                    "positive_inf": math.inf,
                    "negative_inf": -math.inf,
                },
            }
        },
    )
    scored = _scored(
        spec,
        objectives=objectives,
        result_blob={"backend_status": "ok", "hours": [{"hour": 1}], "status": "ok"},
    )
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )

    store.store(spec, scored, created_at="2026-07-06T00:00:00Z")

    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        row = conn.execute(
            "SELECT objectives FROM results WHERE cache_key = ?",
            (expected_key,),
        ).fetchone()
    payload = json.loads(row[0])
    score_components = payload[0]["evidence"]["score_components"]
    loaded = store.fetch(expected_key)

    assert score_components == {
        "negative_inf": "-inf",
        "nan_value": "nan",
        "none_value": None,
        "positive_inf": "inf",
    }
    assert loaded is not None and loaded.objectives is not None
    assert loaded.objectives.evidence[metric]["score_components"] == score_components


def test_store_rejects_json_column_over_limit_before_sqlite_insert(
    monkeypatch,
    tmp_path,
) -> None:
    import simulator.optimize.results_store as results_store

    spec = _base_spec(profile_id="oversized-objective-evidence")
    metric = "oxygen_kg"
    objectives = ObjectiveVector(
        (ObjectiveValue(metric, "maximize", 1.0, "kg"),),
        evidence={metric: {"detail": "x" * 20_000}},
    )
    scored = _scored(spec, objectives=objectives)
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )
    monkeypatch.setattr(
        results_store,
        "_result_column_limit_bytes",
        lambda _conn: 10_000,
    )

    with pytest.raises(ResultStoreWriteRejected) as exc_info:
        store.store(spec, scored, created_at="2026-07-06T00:00:00Z")

    reasons = " ".join(exc_info.value.reasons)
    assert "result_column_payload_too_large" in reasons
    assert "column=objectives" in reasons
    assert "size_bytes=" in reasons
    assert store.lookup(spec) is None


def test_coating_margin_with_shared_authority_round_trips_full_status_payload(
    tmp_path,
) -> None:
    import json
    import math

    from optimizer_fixtures import large_coating_margin
    from simulator.optimize.sso2_evidence import _gate_margin_payload

    metric = "sso2_pn2_fe_drain_silica"
    margin = large_coating_margin(200)
    source_payload = dict(margin.status_payload)
    warning_records = [
        dict(record) for record in source_payload["coating_warning_flags"]
    ]
    warning_records[0].update(
        {
            "diagnostic_tuple": ("phase-a", "phase-b"),
            "diagnostic_nan": math.nan,
            "diagnostic_positive_inf": math.inf,
            "diagnostic_negative_inf": -math.inf,
        }
    )
    source_payload["coating_warning_flags"] = warning_records
    margin = replace(margin, status_payload=source_payload)
    status_payload = margin.status_payload
    authority = status_payload["sticking_alpha_authority"]
    assert len(authority) >= 10_000
    assert len(status_payload["coating_warning_flags"]) == 200
    assert len(status_payload["coating_violation_reasons"]) == 200
    assert all(
        "authority" not in record and "flags" not in record
        for field in ("coating_warning_flags", "coating_violation_reasons")
        for record in status_payload[field]
    )

    evidence = _gate_margin_payload(margin)
    objectives = ObjectiveVector(
        (ObjectiveValue(metric, "maximize", 0.5, "score_0_1"),),
        evidence={metric: evidence},
    )
    stored_margins = _serialize_margins({"coating": margin})
    stored_objectives = _serialize_objectives(objectives)
    authority_bytes = len(json.dumps(
        authority, sort_keys=True, separators=(",", ":")
    ).encode("utf-8"))
    bound = 2 * authority_bytes + 400 * 1024
    assert len(json.dumps(
        stored_margins, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")) < bound
    assert len(json.dumps(
        stored_objectives, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")) < bound

    spec = _base_spec(recipe_id="coating-shared-authority-round-trip")
    scored = replace(
        _scored(spec, objectives=objectives, margins={"coating": margin}),
        feasible=False,
        failure_category=FailureCategory.INFEASIBLE_RECIPE,
        failing_gates=("coating",),
    )
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )

    store.store(spec, scored, created_at="2026-12-04T00:00:00Z")
    loaded = store.lookup(spec)

    assert loaded is not None
    restored_margin = loaded.feasibility_margins["coating"]
    expected_status_payload = {
        **status_payload,
        "coating_warning_flags": [
            {
                **record,
                **({
                    "diagnostic_tuple": ["phase-a", "phase-b"],
                    "diagnostic_nan": "nan",
                    "diagnostic_positive_inf": "inf",
                    "diagnostic_negative_inf": "-inf",
                } if index == 0 else {}),
            }
            for index, record in enumerate(status_payload["coating_warning_flags"])
        ],
    }
    assert restored_margin.status_payload == expected_status_payload
    assert [
        record["hour"] for record in restored_margin.status_payload["coating_warning_flags"]
    ] == list(range(200))
    assert [
        record["hour"] for record in restored_margin.status_payload["coating_violation_reasons"]
    ] == list(range(200))
    restored_first_warning = restored_margin.status_payload[
        "coating_warning_flags"
    ][0]
    assert restored_first_warning["diagnostic_tuple"] == ["phase-a", "phase-b"]
    assert restored_first_warning["diagnostic_nan"] == "nan"
    assert restored_first_warning["diagnostic_positive_inf"] == "inf"
    assert restored_first_warning["diagnostic_negative_inf"] == "-inf"
    assert loaded.objectives is not None
    assert loaded.objectives.evidence[metric] == evidence
    restored_objective = loaded.objectives.evidence[metric]
    assert len(restored_objective["coating_violation_reasons"]) == 200
    assert all(
        "authority" not in record and "flags" not in record
        for record in restored_objective["coating_violation_reasons"]
    )


@pytest.mark.parametrize(
    ("record_value", "record_value_type"),
    ((1.0, float), (True, bool)),
    ids=("float-authority", "bool-authority"),
)
def test_type_distinct_coating_record_authority_survives_result_store_round_trip(
    tmp_path,
    record_value: float | bool,
    record_value_type: type,
) -> None:
    status_payload = {
        "sticking_alpha_authority": {"k": 1},
        "coating_verdict": "violated",
        "coating_violation_reasons": [
            {"reason": "typed authority", "authority": {"k": record_value}},
        ],
    }
    margin = _coating_margin(feasible=False, status_payload=status_payload)
    normalized_record = margin.status_payload["coating_violation_reasons"][0]

    assert type(normalized_record["authority"]["k"]) is record_value_type

    spec = _base_spec(recipe_id=f"coating-type-distinct-{record_value_type.__name__}")
    scored = replace(
        _scored(spec, margins={"coating": margin}),
        feasible=False,
        failure_category=FailureCategory.INFEASIBLE_RECIPE,
        failing_gates=("coating",),
    )
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )

    store.store(spec, scored, created_at="2026-12-04T00:00:00Z")
    loaded = store.lookup(spec)

    assert loaded is not None
    restored_record = loaded.feasibility_margins["coating"].status_payload[
        "coating_violation_reasons"
    ][0]
    assert restored_record["authority"] == {"k": record_value}
    assert type(restored_record["authority"]["k"]) is record_value_type


def test_nullable_objective_value_round_trips_with_status_and_does_not_win_ranking(
    tmp_path,
) -> None:
    metric = "furnace_lifespan_consumed_fraction"
    profile_id = "lifespan-nullability"
    null_spec = _base_spec(profile_id=profile_id, recipe_id="null-lifespan")
    numeric_spec = _base_spec(profile_id=profile_id, recipe_id="numeric-lifespan")
    null_key = cache_key(null_spec)
    numeric_key = cache_key(numeric_spec)
    null_objectives = ObjectiveVector(
        (
            ObjectiveValue(
                metric,
                "minimize",
                None,
                "fraction/run",
                ordinal=0,
            ),
        ),
        evidence={
            metric: {
                "reader": metric,
                "lifespan_cost_status": "threshold_unavailable",
                "lifespan_cost_status_reason": "resinter_threshold_kg is null",
            }
        },
    )
    numeric_objectives = ObjectiveVector(
        (
            ObjectiveValue(
                metric,
                "minimize",
                0.4,
                "fraction/run",
                ordinal=0,
            ),
        ),
        evidence={
            metric: {
                "reader": metric,
                "lifespan_cost_status": "available",
                "lifespan_cost_status_reason": "",
            }
        },
    )
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=null_spec.code_version,
        current_data_digests=null_spec.data_digests,
    )

    store.store(
        null_spec,
        _scored(null_spec, objectives=null_objectives, candidate_id="null"),
        created_at="2026-07-06T00:00:00Z",
    )
    store.store(
        numeric_spec,
        _scored(numeric_spec, objectives=numeric_objectives, candidate_id="numeric"),
        created_at="2026-07-06T00:00:01Z",
    )

    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        scalar_row = conn.execute(
            """
            SELECT value, value_status
            FROM objective_values
            WHERE cache_key = ? AND metric = ?
            """,
            (null_key, metric),
        ).fetchone()
        payload_row = conn.execute(
            "SELECT objectives FROM results WHERE cache_key = ?",
            (null_key,),
        ).fetchone()
    payload = json.loads(payload_row[0])
    loaded = store.fetch(null_key)
    best = store.best(
        null_spec.feedstock_id,
        objective_metric=metric,
        profile_id=profile_id,
        fidelity=null_spec.fidelity,
    )

    assert scalar_row == (None, "threshold_unavailable")
    assert payload[0]["value"] is None
    assert payload[0]["value_status"] == "threshold_unavailable"
    assert loaded is not None and loaded.objectives is not None
    assert loaded.objectives.as_mapping()[metric] is None
    assert loaded.objectives.evidence[metric]["lifespan_cost_status"] == "threshold_unavailable"
    assert best is not None
    assert best.cache_key == numeric_key


def test_objective_evidence_unknown_schema_version_warns_and_reads_absent(tmp_path) -> None:
    metric = "sso2_pn2_fe_drain_silica"
    spec = _base_spec(profile_id="sso2-unknown-version")
    expected_key = cache_key(spec)
    objectives = ObjectiveVector(
        (ObjectiveValue(metric, "maximize", 0.5, "score_0_1", ordinal=0),),
        evidence={
            metric: {
                "reader": metric,
                "status": "available",
                "evidence": {"status": "available"},
            }
        },
    )
    scored = _scored(
        spec,
        objectives=objectives,
        result_blob={"backend_status": "ok", "hours": [{"hour": 1}], "status": "ok"},
    )
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )

    store.store(spec, scored, created_at="2026-07-06T00:00:00Z")
    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        row = conn.execute(
            "SELECT objectives FROM results WHERE cache_key = ?",
            (expected_key,),
        ).fetchone()
        payload = json.loads(row[0])
        payload[0]["evidence_schema_version"] = 999
        conn.execute(
            "UPDATE results SET objectives = ? WHERE cache_key = ?",
            (json.dumps(payload), expected_key),
        )

    with pytest.warns(RuntimeWarning, match="unsupported evidence_schema_version"):
        loaded = store.fetch(expected_key)

    assert loaded is not None and loaded.objectives is not None
    assert loaded.objectives.as_mapping()[metric] == pytest.approx(0.5)
    assert metric not in loaded.objectives.evidence


def test_store_rejects_feasible_out_of_domain_backend_status_reason_from_cache_write(
    tmp_path,
) -> None:
    spec = _base_spec(backend_name="alphamelts")
    non_jsonable_trace = {
        "backend_status": "out_of_domain",
        "backend_authoritative": True,
        "snapshots": [{"mass_balance_error_pct": 0.0}],
        "per_hour": [object()],
    }
    scored = ScoredResult(
        candidate_id="candidate-ood",
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=_objectives(),
        feasibility_margins={"delivered_stream_purity": _margin()},
        failing_gates=(),
        run_reference=RunReference(
            status="ok",
            trace=non_jsonable_trace,
            backend_status="out_of_domain",
            backend_status_reason="forbidden_species",
        ),
        notes=("backend_status_reason=forbidden_species",),
    )
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )

    with pytest.raises(ResultStoreWriteRejected) as exc_info:
        store.store(spec, scored, created_at="2026-06-20T00:00:00Z")

    assert "out_of_domain_provenance" in exc_info.value.reasons
    assert store.lookup(spec) is None


def test_lookup_deserializes_sparse_legacy_evalspec_digest_metadata(tmp_path) -> None:
    spec = _base_spec()
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )
    store.store(
        spec,
        _scored(spec, candidate_id="stored", oxygen=1.0),
        created_at="2026-06-18T00:00:00Z",
    )
    key = cache_key(spec)
    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        payload = json.loads(
            conn.execute(
                "SELECT eval_spec FROM results WHERE cache_key = ?",
                (key,),
            ).fetchone()[0]
        )
        payload["data_digests"].pop("materials")
        payload["data_digests"].pop("species_catalog")
        payload["data_digests"].pop("foulant_thermo")
        conn.execute(
            "UPDATE results SET eval_spec = ? WHERE cache_key = ?",
            (json.dumps(payload), key),
        )

    loaded = store.fetch(key)

    assert loaded is not None
    assert loaded.eval_spec is not None
    assert "materials" not in loaded.eval_spec.data_digests
    assert "species_catalog" not in loaded.eval_spec.data_digests
    assert "foulant_thermo" not in loaded.eval_spec.data_digests


def test_deserialize_coating_margin_rederives_feasible_from_grounded_authority() -> None:
    payload = _serialize_margins(
        {
            "coating": _coating_margin(
                feasible=False,
                status_payload={
                    "deposited_species": ["SiO"],
                    "authoritative_for_coating": True,
                },
            )
        }
    )

    margins = _deserialize_margins(payload)

    assert margins["coating"].authoritative is False
    assert margins["coating"].feasible is True


def test_deserialize_legacy_non_coating_margin_defaults_non_authoritative() -> None:
    margins = _deserialize_margins(
        {
            "delivered_stream_purity": {
                "gate": "delivered_stream_purity",
                "feasible": True,
                "margin": 1.0,
                "threshold": {
                    "id": "purity-threshold",
                    "value": 1.0,
                    "units": "fraction",
                    "source": "profile",
                    "source_ref": "legacy profile",
                },
                "observed": 2.0,
                "detail": "legacy purity margin",
            }
        }
    )

    assert margins["delivered_stream_purity"].status == "warning"
    assert margins["delivered_stream_purity"].authoritative is False
    assert margins["delivered_stream_purity"].output_status == "status_bearing"


def test_legacy_unavailable_coating_margin_is_not_selected(tmp_path) -> None:
    spec = _base_spec(recipe_id="legacy-unavailable-coating")
    db_path = tmp_path / "results.sqlite"
    store = ResultStore(
        db_path,
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )
    store.store(
        spec,
        _scored(
            spec,
            margins={
                "delivered_stream_purity": _margin(),
                "coating": _coating_margin(feasible=True),
            },
        ),
        created_at="2026-06-18T00:00:00Z",
    )

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT feasibility_margins FROM results WHERE cache_key = ?",
            (cache_key(spec),),
        ).fetchone()
        assert row is not None
        margins = json.loads(row[0])
        legacy = margins["coating"]
        legacy["status"] = "unavailable"
        legacy["output_status"] = "status_bearing"
        legacy.pop("observed", None)
        legacy.pop("status_payload", None)
        conn.execute(
            "UPDATE results SET feasibility_margins = ?, feasible = 1, failing_gates = ? "
            "WHERE cache_key = ?",
            (json.dumps(margins), json.dumps([]), cache_key(spec)),
        )

    loaded = store.lookup(spec)

    assert loaded is not None
    coating = loaded.feasibility_margins["coating"]
    assert coating.status == "unavailable"
    assert coating.feasible is False
    assert coating.authoritative is False
    assert coating.status_payload["coating_verdict"] == "unavailable"
    assert loaded.feasible is False
    assert store.best(spec.feedstock_id, objective_metric="oxygen_kg") is None


def test_lookup_rederives_stale_false_feasible_from_margins(tmp_path) -> None:
    spec = _base_spec()
    db_path = tmp_path / "results.sqlite"
    store = ResultStore(
        db_path,
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )
    store.store(spec, _scored(spec), created_at="2026-06-18T00:00:00Z")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            UPDATE results
            SET feasible = 0, failing_gates = ?
            WHERE cache_key = ?
            """,
            (json.dumps(["delivered_stream_purity"]), cache_key(spec)),
        )

    loaded = store.lookup(spec)

    assert loaded is not None
    assert loaded.feasible is True
    assert loaded.failing_gates == ()


def test_strict_eval_spec_storage_omits_inactive_vapor_fallback_provider(tmp_path) -> None:
    spec = _base_spec(
        vapor_pressure_provider_id="vaporock",
        vapor_pressure_fallback_provider_id="builtin-vapor-pressure",
        allow_fallback_vapor=False,
        force_builtin_vapor_pressure=False,
    )
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )

    store.store(spec, _scored(spec), created_at="2026-06-15T00:00:00Z")

    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        row = conn.execute("SELECT eval_spec FROM results").fetchone()
    payload = json.loads(str(row[0]))
    loaded = store.lookup(spec)

    assert payload["vapor_pressure_provider_id"] == "vaporock"
    assert payload["allow_fallback_vapor"] is False
    assert payload["force_builtin_vapor_pressure"] is False
    assert "vapor_pressure_fallback_provider_id" not in payload
    assert loaded is not None
    assert loaded.eval_spec == spec


def test_result_store_eval_spec_omits_default_stage0_exit_stop(tmp_path) -> None:
    full_run = _base_spec(stop_at_stage0_exit=False)
    stage0_run = _base_spec(stop_at_stage0_exit=True)
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=full_run.code_version,
        current_data_digests=full_run.data_digests,
    )

    store.store(full_run, _scored(full_run), created_at="2026-06-17T00:00:00Z")
    store.store(stage0_run, _scored(stage0_run), created_at="2026-06-17T00:00:01Z")

    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        rows = dict(
            conn.execute(
                "SELECT cache_key, eval_spec FROM results"
            ).fetchall()
        )

    full_payload = json.loads(rows[cache_key(full_run)])
    stage0_payload = json.loads(rows[cache_key(stage0_run)])

    assert "stop_at_stage0_exit" not in full_payload
    assert stage0_payload["stop_at_stage0_exit"] is True
    assert store.lookup(full_run).eval_spec == full_run
    assert store.lookup(stage0_run).eval_spec == stage0_run


@pytest.mark.parametrize("backend_status", ("unavailable", "diagnostic_stub", "ok"))
def test_feasible_backend_without_authority_rejected_from_cache_write(
    tmp_path,
    backend_status: str,
) -> None:
    spec = _base_spec()
    scored = _scored(
        spec,
        result_blob={
            "backend_status": backend_status,
            "backend_authoritative": False,
            "execution_status": "completed",
        },
    )
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )

    with pytest.raises(ResultStoreWriteRejected) as exc_info:
        store.store(spec, scored, created_at="2026-05-31T00:00:00Z")

    expected_reason = (
        "evidence_class_non_authoritative:internal-analytical"
        if backend_status == "diagnostic_stub"
        else "non_authoritative_backend"
    )
    assert expected_reason in exc_info.value.reasons
    assert store.lookup(spec) is None


def test_lookup_rejects_poisoned_run_reference_canonical_fields(tmp_path) -> None:
    spec = _base_spec()
    db_path = tmp_path / "results.sqlite"
    store = ResultStore(
        db_path,
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )
    store.store(spec, _scored(spec), created_at="2026-05-31T00:00:00Z")

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT run_reference FROM results WHERE cache_key = ?",
            (cache_key(spec),),
        ).fetchone()
        payload = json.loads(row[0])
        payload.pop("evidence_class", None)
        payload.update(
            {
                "backend_name": ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
                "backend_status": "ok",
                "backend_authoritative": True,
                "label_source": LabelSource.BACKEND_INTERNAL_ANALYTICAL.value,
                "certification_allowed": True,
            }
        )
        conn.execute(
            "UPDATE results SET run_reference = ? WHERE cache_key = ?",
            (json.dumps(payload), cache_key(spec)),
        )

    with pytest.raises(FidelityVocabularyTranslationError, match="certification_allowed"):
        store.lookup(spec)


def test_composition_target_metric_and_evalspec_metadata_round_trip(tmp_path) -> None:
    spec = _base_spec(
        target_spec_id="pc-glass-clear",
        target_spec_digest="target-digest",
        target_maturity={"mode": "campaign_hours", "campaign": "C2B", "hours": 24},
        target_provenance={
            "thermal_window": "C2B window 1260-1480 C",
            "composition_window": {
                "oxides": {
                    "Fe2O3": {
                        "tier": "clear_container",
                        "needs_experiment": True,
                        "min": 0.0,
                        "max": 1.0,
                    }
                }
            }
        },
    )
    objectives = ObjectiveVector(
        (
            ObjectiveValue(
                "composition_target:pc-glass-clear",
                "maximize",
                1.0,
                "score_0_1",
                ordinal=0,
            ),
        )
    )
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )

    store.store(
        spec,
        _scored(spec, objectives=objectives),
        created_at="2026-06-10T00:00:00Z",
    )

    loaded = store.lookup(spec)
    assert loaded is not None
    assert loaded.eval_spec is not None
    assert loaded.eval_spec.target_spec_id == "pc-glass-clear"
    assert loaded.eval_spec.target_spec_digest == "target-digest"
    assert loaded.eval_spec.target_maturity["campaign"] == "C2B"
    row = loaded.eval_spec.target_provenance["composition_window"]["oxides"]["Fe2O3"]
    assert row["tier"] == "clear_container"
    assert row["needs_experiment"] is True
    assert loaded.eval_spec.target_provenance["thermal_window"] == "C2B window 1260-1480 C"
    assert loaded.objectives is not None
    assert loaded.objectives.as_mapping()["composition_target:pc-glass-clear"] == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("bad_result", "message"),
    (
        (
            lambda spec: replace(_scored(spec), cache_key=None),
            "result artifact missing cache_key",
        ),
        (
            lambda spec: _artifact_copy(_scored(spec), objectives=None),
            "result artifact missing objectives",
        ),
        (
            lambda spec: replace(_infeasible(spec), failure_category=None),
            "result artifact missing failure_category",
        ),
        (
            lambda spec: replace(_scored(spec), feasibility_margins={}),
            "result artifact missing feasibility_margins",
        ),
        (
            lambda spec: replace(
                _scored(spec),
                run_reference=RunReference(status="ok", trace={"hours": [{"hour": 1}]}),
            ),
            "result artifact missing backend_status",
        ),
    ),
)
def test_store_result_artifact_missing_required_fields_raise_named(
    tmp_path,
    bad_result,
    message: str,
) -> None:
    spec = _base_spec()
    store = ResultStore(tmp_path / "results.sqlite")

    with pytest.raises(ValueError, match=message):
        store.store(spec, bad_result(spec), created_at="2026-01-01T00:00:00Z")

    assert store.lookup(spec) is None


def test_grounded_result_feasible_fails_closed_without_rederivable_margins() -> None:
    assert grounded_result_feasible(
        True,
        failure_category=None,
        margins={},
    ) is False
    assert grounded_result_feasible(
        False,
        failure_category=None,
        margins={},
    ) is False
    assert grounded_result_feasible(
        False,
        failure_category="",
        margins={"delivered_stream_purity": _margin()},
    ) is True
    assert grounded_result_feasible(
        True,
        failure_category=None,
        margins={"delivered_stream_purity": _margin(feasible=False)},
    ) is False


@pytest.mark.parametrize(
    ("stored_feasible", "margins_payload"),
    (
        (1, "{malformed-json"),
        (1, "{}"),
        (1, '{"mass_balance":{"status":"legacy"}}'),
        (0, "{}"),
    ),
)
def test_lookup_fails_closed_for_ungroundable_feasibility_margins(
    tmp_path,
    stored_feasible: int,
    margins_payload: str,
) -> None:
    spec = _base_spec(recipe_id=f"ungroundable-{stored_feasible}-{len(margins_payload)}")
    store = ResultStore(tmp_path / "results.sqlite")
    store.store(spec, _scored(spec), created_at="2026-01-01T00:00:00Z")

    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        conn.execute(
            """
            UPDATE results
            SET feasible = ?, failure_category = NULL, feasibility_margins = ?
            WHERE cache_key = ?
            """,
            (stored_feasible, margins_payload, cache_key(spec)),
        )

    loaded = store.lookup(spec)

    assert loaded is not None
    assert loaded.feasible is False
    # Bad feasibility evidence cannot invalidate a separately stored yield vector.
    assert loaded.objectives == _objectives()
    assert loaded.feasibility_margins == {}


def test_lookup_leaves_empty_objectives_empty_for_infeasible_rows(tmp_path) -> None:
    spec = _base_spec(recipe_id="infeasible-empty-objectives")
    store = ResultStore(tmp_path / "infeasible-empty.sqlite")
    store.store(spec, _infeasible(spec), created_at="2026-09-30T00:00:00Z")

    loaded = store.lookup(spec)

    assert loaded is not None
    assert loaded.feasible is False
    assert loaded.objectives is None


@pytest.mark.parametrize(
    ("bad_result", "expected_reason"),
    (
        (
            lambda spec: _scored(
                spec,
                result_blob=_admissible_trace(
                    {"snapshots": [{"mass_balance_error_pct": 1.0e-8}]}
                ),
            ),
            "mass_balance_closure_breach",
        ),
        (
            lambda spec: _scored(
                spec,
                product_summary={
                    "oxygen_kg": 10.0,
                    "mass_closure": {
                        "status": "pending",
                        "mass_balance_error_pct": 0.0,
                    },
                },
            ),
            "mass_balance_closure_not_closed:pending",
        ),
        (
            lambda spec: ScoredResult(
                candidate_id="candidate-ood",
                eval_spec=spec,
                cache_key=cache_key(spec),
                feasible=True,
                objectives=_objectives(),
                feasibility_margins={
                    "delivered_stream_purity": _margin()
                },
                failing_gates=(),
                run_reference=RunReference(
                    status="ok",
                    trace=_admissible_trace(
                        {
                            "backend_status": "out_of_domain",
                            "backend_status_reason": "forbidden_species",
                        }
                    ),
                    backend_status="out_of_domain",
                    backend_authoritative=True,
                    backend_status_reason="forbidden_species",
                ),
                notes=("backend_status=out_of_domain",),
            ),
            "out_of_domain_provenance",
        ),
        (
            lambda spec: _scored(
                spec,
                result_blob=_admissible_trace({"backend_authoritative": False}),
            ),
            "non_authoritative_backend",
        ),
        (
            lambda spec: _scored(
                spec,
                result_blob=_admissible_trace(
                    {
                        "backend_status": "unavailable",
                        "backend_authoritative": False,
                    }
                ),
            ),
            "non_authoritative_backend",
        ),
        (
            lambda spec: _scored(
                spec,
                result_blob=_admissible_trace(
                    {
                        "backend_status": "diagnostic_stub",
                        "backend_authoritative": True,
                    }
                ),
            ),
            "backend_authority_contradicts_status:diagnostic_stub",
        ),
        (
            lambda spec: _scored(
                spec,
                result_blob=_admissible_trace(
                    {
                        "backend_status": "unavailable",
                        "backend_authoritative": True,
                    }
                ),
            ),
            "feasible_result_carries_degrading_backend_status:unavailable",
        ),
        (
            lambda spec: _scored(
                spec,
                result_blob=_admissible_trace({"cache_state": "cached_interpolated"}),
            ),
            "approximate_reduced_real_cache_state:cached_interpolated",
        ),
        (
            lambda spec: _scored(
                spec,
                result_blob=_admissible_trace(
                    {"reduced_real_cache_state": "cached_physics_bucket"}
                ),
            ),
            "approximate_reduced_real_cache_state:cached_physics_bucket",
        ),
        (
            lambda spec: _scored(
                spec,
                result_blob=_admissible_trace(
                    {
                        "backend_status": "diagnostic_stub",
                        "backend_authoritative": False,
                    }
                ),
            ),
            "evidence_class_non_authoritative:internal-analytical",
        ),
        (
            lambda spec: _scored(
                spec,
                result_blob=_admissible_trace(
                    {
                        "backend_status": "ok",
                        "backend_authoritative": True,
                        "snapshots": [],
                    }
                ),
            ),
            "no_mass_balance_proof",
        ),
    ),
)
def test_store_rejects_inadmissible_cache_writes_reason_coded_and_unwritten(
    tmp_path,
    bad_result,
    expected_reason: str,
) -> None:
    spec = _base_spec()
    store = ResultStore(tmp_path / "results.sqlite")

    with pytest.raises(ResultStoreWriteRejected) as exc_info:
        store.store(spec, bad_result(spec), created_at="2026-01-01T00:00:00Z")

    assert any(reason.startswith(expected_reason) for reason in exc_info.value.reasons)
    assert store.lookup(spec) is None
    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        assert conn.execute("SELECT count(*) FROM results").fetchone()[0] == 0


@pytest.mark.parametrize(
    "backend_status", sorted(DEGRADING_INTENT_RESULT_STATUSES)
)
def test_store_rejects_feasible_rows_with_every_degrading_backend_status(
    tmp_path,
    backend_status: str,
) -> None:
    """Feasibility contradicts a degrading run status, even if the backend is authoritative.

    The predicate is feasible-vs-degrading: an authoritative backend may
    refuse work, but that refusal cannot produce a feasible cache row.
    """
    spec = _base_spec(backend_name="alphamelts")
    store = ResultStore(tmp_path / "results.sqlite")
    scored = _scored(
        spec,
        result_blob=_admissible_trace(
            {
                "backend_status": backend_status,
                "backend_authoritative": True,
            }
        ),
    )

    with pytest.raises(ResultStoreWriteRejected) as exc_info:
        store.store(spec, scored, created_at="2026-10-28T00:00:00Z")

    assert (
        f"feasible_result_carries_degrading_backend_status:{backend_status}"
        in exc_info.value.reasons
    )
    assert store.lookup(spec) is None


@pytest.mark.parametrize(
    "result_blob",
    (
        {"backend_authoritative": False},
        {"snapshots": [{"mass_balance_error_pct": 1.0e-8}]},
        {
            "backend_status": "unavailable",
            "backend_authoritative": False,
            "snapshots": [],
        },
    ),
)
def test_store_accepts_non_feasible_provenance_rows_with_poison_truth_markers(
    tmp_path,
    result_blob: Mapping[str, object],
) -> None:
    spec = _base_spec()
    trace = _admissible_trace(result_blob)
    scored = replace(
        _infeasible(spec),
        run_reference=RunReference(
            status="ok",
            trace=trace,
            product_summary={"oxygen_kg": 0.0},
        ),
    )
    store = ResultStore(tmp_path / "results.sqlite")

    store.store(spec, scored, created_at="2026-01-01T00:00:00Z")

    loaded = store.lookup(spec)
    assert loaded is not None
    assert loaded.feasible is False
    assert loaded.failure_category is FailureCategory.INFEASIBLE_RECIPE
    assert loaded.run_reference is not None
    assert loaded.run_reference.trace == trace
    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        assert conn.execute("SELECT count(*) FROM results").fetchone()[0] == 1


def test_store_accepts_closure_clean_authoritative_in_domain_cache_write(
    tmp_path,
) -> None:
    spec = _base_spec()
    store = ResultStore(tmp_path / "results.sqlite")

    store.store(spec, _scored(spec), created_at="2026-01-01T00:00:00Z")

    assert store.lookup(spec) is not None
    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        assert conn.execute("SELECT count(*) FROM results").fetchone()[0] == 1


@pytest.mark.parametrize(
    ("trace_overrides", "product_summary_overrides", "expected_reason"),
    (
        (
            {"snapshots": [{"mass_balance_error_pct": 1.0}]},
            {},
            "mass_balance_closure_breach",
        ),
        ({"backend_status": "out_of_domain"}, {}, "out_of_domain_provenance"),
        (
            {"per_hour_summary": [{"reduced_real_cache_state": "cached_interpolated"}]},
            {},
            "approximate_reduced_real_cache_state:cached_interpolated",
        ),
        ({}, {"backend_name": "alphamelts"}, "backend_name_carrier_disagreement"),
    ),
)
def test_internal_analytical_cache_keeps_other_write_rejections(
    tmp_path,
    trace_overrides: Mapping[str, object],
    product_summary_overrides: Mapping[str, object],
    expected_reason: str,
) -> None:
    spec = _base_spec()
    scored = _analytical_scored(
        spec,
        trace_overrides=trace_overrides,
        product_summary_overrides=product_summary_overrides,
    )
    store = ResultStore(tmp_path / "results.sqlite")

    with pytest.raises(ResultStoreWriteRejected) as exc_info:
        store.store(spec, scored, created_at="2026-06-01T00:00:00Z")

    assert any(reason.startswith(expected_reason) for reason in exc_info.value.reasons)
    assert store.lookup(spec) is None


@pytest.mark.parametrize(
    "carrier",
    ("run_reference", "trace", "product_summary"),
)
@pytest.mark.parametrize(
    ("backend_name", "rejected_as"),
    [
        (
            ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
            ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        ),
        (
            LEGACY_ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
            ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        ),
    ],
)
def test_store_rejects_analytical_backend_aliases_across_identity_carriers(
    tmp_path,
    carrier: str,
    backend_name: str,
    rejected_as: str,
) -> None:
    spec = _base_spec()
    trace = _admissible_trace(
        {"backend_name": backend_name} if carrier == "trace" else None
    )
    product_summary = {
        "oxygen_kg": 10.0,
        **({"backend_name": backend_name} if carrier == "product_summary" else {}),
    }
    scored = replace(
        _scored(spec),
        run_reference=RunReference(
            status="ok",
            trace=trace,
            product_summary=product_summary,
            backend_name=backend_name if carrier == "run_reference" else None,
        ),
    )
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )

    with pytest.raises(ResultStoreWriteRejected) as exc_info:
        store.store(spec, scored, created_at="2026-06-01T00:00:00Z")

    assert f"backend_name_non_authoritative:{rejected_as}" in exc_info.value.reasons
    assert store.lookup(spec) is None


@pytest.mark.parametrize(
    "backend_name",
    (
        "",
        "totally-made-up-xyz",
        "ok",
        "diagnostic-shadow",
        "C-henrian-screen",
        "B-dilute-screen",
        "EXT-SP",
    ),
)
def test_store_rejects_other_untrusted_product_summary_backend_names(
    tmp_path,
    backend_name: str,
) -> None:
    spec = _base_spec()
    scored = replace(
        _scored(spec),
        run_reference=RunReference(
            status="ok",
            trace=_admissible_trace(),
            product_summary={"oxygen_kg": 10.0, "backend_name": backend_name},
        ),
    )
    store = ResultStore(tmp_path / "results.sqlite")

    with pytest.raises(ResultStoreWriteRejected) as exc_info:
        store.store(spec, scored, created_at="2026-06-01T00:00:00Z")

    assert f"backend_name_non_authoritative:{backend_name}" in exc_info.value.reasons
    assert store.lookup(spec) is None


@pytest.mark.parametrize(
    ("requested_name", "backend_name", "evidence_class", "expected_reason"),
    (
        (
            "totally-made-up-xyz",
            None,
            None,
            "backend_name_non_authoritative:missing",
        ),
        (
            "alphamelts",
            None,
            "diagnostic-shadow",
            "certification_forbidden",
        ),
        (
            "cached-real",
            "cached-real",
            None,
            "backend_name_requires_inherited_evidence_class:cached-real",
        ),
        (
            "cached-real",
            "cached-real",
            "diagnostic-shadow",
            "evidence_class_non_authoritative:diagnostic-shadow",
        ),
    ),
)
def test_store_rejects_shared_backend_evidence_authority_failures(
    tmp_path,
    requested_name: str,
    backend_name: str | None,
    evidence_class: str | None,
    expected_reason: str,
) -> None:
    spec = _base_spec(backend_name=requested_name)
    scored = replace(
        _scored(spec),
        run_reference=RunReference(
            status="ok",
            trace=_admissible_trace(),
            product_summary={"oxygen_kg": 10.0},
            backend_name=backend_name,
            evidence_class=evidence_class,
        ),
    )
    store = ResultStore(tmp_path / "results.sqlite")

    with pytest.raises(ResultStoreWriteRejected) as exc_info:
        store.store(spec, scored, created_at="2026-06-01T00:00:00Z")

    assert expected_reason in exc_info.value.reasons
    assert store.lookup(spec) is None


@pytest.mark.parametrize(
    ("reference_name", "trace_name", "summary_name", "denied_name"),
    (
        ("alphamelts", "totally-made-up-xyz", None, "totally-made-up-xyz"),
        (None, "alphamelts", "diagnostic-shadow", "diagnostic-shadow"),
    ),
)
def test_store_rejects_backend_name_carrier_disagreement_without_masking(
    tmp_path,
    reference_name: str | None,
    trace_name: str,
    summary_name: str | None,
    denied_name: str,
) -> None:
    spec = _base_spec(backend_name="alphamelts")
    summary = {"oxygen_kg": 10.0}
    if summary_name is not None:
        summary["backend_name"] = summary_name
    scored = replace(
        _scored(spec),
        run_reference=RunReference(
            status="ok",
            trace=_admissible_trace({"backend_name": trace_name}),
            product_summary=summary,
            backend_name=reference_name,
        ),
    )
    store = ResultStore(tmp_path / "results.sqlite")

    with pytest.raises(ResultStoreWriteRejected) as exc_info:
        store.store(spec, scored, created_at="2026-06-01T00:00:00Z")

    assert any(
        reason.startswith("backend_name_carrier_disagreement:")
        for reason in exc_info.value.reasons
    )
    assert f"backend_name_non_authoritative:{denied_name}" in exc_info.value.reasons
    assert store.lookup(spec) is None


@pytest.mark.parametrize(
    (
        "reference_status",
        "trace_status",
        "reference_authoritative",
        "trace_authoritative",
        "expected_reason",
    ),
    (
        (
            "ok",
            "ok",
            True,
            False,
            "backend_authoritative_carrier_disagreement:False|True",
        ),
        (
            "ok",
            "unavailable",
            True,
            True,
            "backend_status_carrier_disagreement:'ok'|'unavailable'",
        ),
    ),
)
def test_store_rejects_authority_and_status_carrier_disagreement_without_masking(
    tmp_path,
    reference_status: str,
    trace_status: str,
    reference_authoritative: bool,
    trace_authoritative: bool,
    expected_reason: str,
) -> None:
    spec = _base_spec(backend_name="alphamelts")
    base = _scored(spec)
    assert base.run_reference is not None
    scored = replace(
        base,
        run_reference=RunReference(
            status="ok",
            trace=_admissible_trace(
                {
                    "backend_name": "alphamelts",
                    "backend_status": trace_status,
                    "backend_authoritative": trace_authoritative,
                }
            ),
            product_summary=base.run_reference.product_summary,
            backend_name="alphamelts",
            backend_status=reference_status,
            backend_authoritative=reference_authoritative,
        ),
    )
    store = ResultStore(tmp_path / "results.sqlite")

    with pytest.raises(ResultStoreWriteRejected) as exc_info:
        store.store(spec, scored, created_at="2026-06-01T00:00:00Z")

    assert expected_reason in exc_info.value.reasons
    assert store.lookup(spec) is None


def test_store_rejects_presented_inherited_evidence_requirement(tmp_path) -> None:
    spec = _base_spec(backend_name="alphamelts")
    base = _scored(spec)
    assert base.run_reference is not None
    scored = replace(
        base,
        run_reference=replace(
            base.run_reference,
            product_summary={
                **dict(base.run_reference.product_summary),
                "backend_name": "alphamelts",
                "backend_status": "ok",
                "backend_authoritative": True,
                "evidence_class": "melts",
                "certification_allowed": True,
                "requires_inherited_evidence_class": True,
            },
        ),
    )
    store = ResultStore(tmp_path / "results.sqlite")

    with pytest.raises(ResultStoreWriteRejected) as exc_info:
        store.store(spec, scored, created_at="2026-06-01T00:00:00Z")

    assert "inherited_evidence_class_required" in exc_info.value.reasons
    assert store.lookup(spec) is None


def test_existing_row_trust_metadata_is_marked_without_rejection_or_reranking_on_read(
    tmp_path,
) -> None:
    low_spec = _base_spec(recipe_id="legacy-low")
    winner_spec = replace(low_spec, recipe_id="legacy-winner")
    store = ResultStore(tmp_path / "results.sqlite")
    store.store(
        low_spec,
        _scored(low_spec, candidate_id="low", oxygen=5.0),
        created_at="t1",
    )
    store.store(
        winner_spec,
        _scored(winner_spec, candidate_id="winner", oxygen=10.0),
        created_at="t2",
    )
    winner_before = store.best(low_spec.feedstock_id, objective_metric="oxygen_kg")
    assert winner_before is not None

    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        raw_reference = conn.execute(
            "SELECT run_reference FROM results WHERE cache_key = ?",
            (cache_key(winner_spec),),
        ).fetchone()[0]
        reference = json.loads(raw_reference)
        reference["product_summary"]["backend_name"] = "diagnostic-shadow"
        conn.execute(
            "UPDATE results SET run_reference = ? WHERE cache_key = ?",
            (json.dumps(reference), cache_key(winner_spec)),
        )
        conn.commit()

    loaded = store.lookup(winner_spec)
    winner_after = store.best(low_spec.feedstock_id, objective_metric="oxygen_kg")

    assert loaded is not None
    assert winner_after is not None
    assert winner_after.candidate_id == winner_before.candidate_id == "winner"
    assert winner_after.objectives == winner_before.objectives
    assert loaded.feasible is True
    assert any(
        note.startswith("result_store_read_compatibility_rejections:")
        for note in loaded.notes
    )
    assert any(
        note.startswith("result_store_read_compatibility_rejections:")
        for note in winner_after.notes
    )


def test_existing_row_missing_serialized_evidence_stays_missing_and_is_marked(
    tmp_path,
) -> None:
    spec = _base_spec(recipe_id="legacy-missing-evidence", backend_name="alphamelts")
    base = _scored(spec)
    assert base.run_reference is not None
    scored = replace(
        base,
        run_reference=RunReference(
            status="ok",
            trace=_admissible_trace(
                {
                    "backend_name": "alphamelts",
                    "engine_version": _HONEST_ADAPTER_ENGINE_VERSION,
                    "diagnostics": {
                        "backend_name": "alphamelts",
                        "engine_version": _HONEST_ADAPTER_ENGINE_VERSION,
                    },
                }
            ),
            product_summary=base.run_reference.product_summary,
            backend_name="alphamelts",
            backend_status="ok",
            backend_authoritative=True,
            evidence_class="melts",
        ),
    )
    store = ResultStore(tmp_path / "results.sqlite")
    store.store(spec, scored, created_at="t1")

    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        raw_reference, raw_blob = conn.execute(
            "SELECT run_reference, result_blob FROM results WHERE cache_key = ?",
            (cache_key(spec),),
        ).fetchone()
        reference = json.loads(raw_reference)
        blob = json.loads(raw_blob)
        reference.pop("evidence_class", None)
        reference.pop("certification_allowed", None)
        blob.pop("evidence_class", None)
        blob.pop("certification_allowed", None)
        conn.execute(
            "UPDATE results SET run_reference = ?, result_blob = ? WHERE cache_key = ?",
            (json.dumps(reference), json.dumps(blob), cache_key(spec)),
        )
        conn.commit()

    loaded = store.lookup(spec)

    assert loaded is not None
    assert loaded.run_reference is not None
    assert loaded.run_reference.evidence_class is None
    assert loaded.run_reference.certification_allowed is None
    assert any(
        note.startswith("result_store_read_compatibility_rejections:")
        and "missing_evidence_class" in note
        for note in loaded.notes
    ), loaded.notes


def test_existing_row_malformed_authority_is_marked_without_refusing_read(
    tmp_path,
) -> None:
    spec = _base_spec(recipe_id="legacy-malformed-authority")
    store = ResultStore(tmp_path / "results.sqlite")
    store.store(spec, _scored(spec), created_at="t1")

    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        raw_blob = conn.execute(
            "SELECT result_blob FROM results WHERE cache_key = ?",
            (cache_key(spec),),
        ).fetchone()[0]
        result_blob = json.loads(raw_blob)
        result_blob["backend_authoritative"] = "not-a-bool"
        conn.execute(
            "UPDATE results SET result_blob = ? WHERE cache_key = ?",
            (json.dumps(result_blob), cache_key(spec)),
        )
        conn.commit()

    loaded = store.lookup(spec)

    assert loaded is not None
    assert loaded.feasible is True
    assert any(
        note.startswith("result_store_read_compatibility_rejections:")
        and "backend_authoritative_carrier_disagreement:False|True" in note
        for note in loaded.notes
    ), loaded.notes


def test_store_rejects_nan_margin_numbers(tmp_path) -> None:
    spec = _base_spec()
    store = ResultStore(tmp_path / "results.sqlite")
    scored = _scored(
        spec,
        margins={"delivered_stream_purity": _margin(margin=math.nan)},
    )

    with pytest.raises(ValueError, match="delivered_stream_purity.margin is NaN"):
        store.store(spec, scored, created_at="2026-01-01T00:00:00Z")

    assert store.lookup(spec) is None


def test_lookup_miss_returns_none(tmp_path) -> None:
    store = ResultStore(tmp_path / "results.sqlite")
    assert store.lookup(_base_spec()) is None


def test_result_store_mre_policy_collision_misses(tmp_path) -> None:
    off = _base_spec(c5_enabled=False, mre_max_voltage_V=0.0, mre_target_species="")
    enabled = _base_spec(c5_enabled=True, mre_max_voltage_V=0.0, mre_target_species="")
    si_target = _base_spec(
        c5_enabled=True,
        mre_max_voltage_V=1.45,
        mre_target_species="SiO2",
    )
    ti_target = _base_spec(
        c5_enabled=True,
        mre_max_voltage_V=1.70,
        mre_target_species="TiO2",
    )
    specs = (off, enabled, si_target, ti_target)
    store = ResultStore(tmp_path / "results.sqlite")

    assert len({cache_key(spec) for spec in specs}) == 4
    store.store(off, _scored(off, candidate_id="off"), created_at="t0")

    assert store.lookup(off) is not None
    assert store.lookup(enabled) is None
    assert store.lookup(si_target) is None
    assert store.lookup(ti_target) is None

    for idx, spec in enumerate(specs[1:], start=1):
        store.store(spec, _scored(spec, candidate_id=f"mre-{idx}"), created_at=f"t{idx}")

    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        row_count = conn.execute("SELECT count(*) FROM results").fetchone()[0]
    assert row_count == 4


def test_lab_overlay_result_scope_selector_isolates_non_empty_scopes(tmp_path) -> None:
    industrial = _base_spec(recipe_id="industrial")
    lab = replace(
        industrial,
        recipe_id="lab-robinot",
        lab_alpha_digest="robinot-alpha-v1",
        geometry_digest="robinot-geometry-v1",
        effective_exposed_area_m2=0.000314,
        area_basis="gram_lab_exposed_melt",
        oxide_vapor_ceiling_digest="oxide-ceiling-v1",
        sink_channel_evidence_digests={
            "deposit_gettering_diagnostic": "deposit-evidence-v1",
            "plume_oxidation_diagnostic": "plume-evidence-v1",
        },
    )
    sink_mode = replace(
        industrial,
        recipe_id="lab-sink-mode",
        chemistry_kernel={
            **industrial.chemistry_kernel,
            "oxygen_sink_channel_mode": "deposit_gettering_diagnostic",
        },
    )
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=industrial.code_version,
        current_data_digests=industrial.data_digests,
    )

    store.store(industrial, _scored(industrial, candidate_id="industrial"), created_at="t0")
    store.store(lab, _scored(lab, candidate_id="lab"), created_at="t1")
    store.store(sink_mode, _scored(sink_mode, candidate_id="sink-mode"), created_at="t2")

    assert store.lookup(lab) is not None
    assert store.lookup(sink_mode) is not None
    assert [row.candidate_id for row in store.query(industrial.feedstock_id)] == [
        "sink-mode",
        "lab",
        "industrial"
    ]
    assert [
        row.candidate_id
        for row in store.query(lab.feedstock_id, result_scope=result_scope_payload(lab))
    ] == ["lab"]
    assert [
        row.candidate_id
        for row in store.query(
            sink_mode.feedstock_id,
            result_scope=result_scope_payload(sink_mode),
        )
    ] == ["sink-mode"]

    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        scopes = {
            row[0]: json.loads(row[1])
            for row in conn.execute(
                "SELECT candidate_id, result_scope FROM results ORDER BY candidate_id"
            )
        }
    assert scopes["industrial"] == {}
    assert scopes["lab"]["effective_exposed_area_m2"] == "0.000314000"
    assert "sink_channel_evidence_digests" not in scopes["lab"]
    assert scopes["sink-mode"] == {
        "oxygen_sink_channel_mode": "deposit_gettering_diagnostic"
    }


def test_empty_result_scope_selector_matches_base_selector_byte_for_byte() -> None:
    expected_where = "feedstock_id = ? AND profile_id = ? AND fidelity = ?"
    expected_params = (
        "lunar_mare_low_ti",
        "oxygen-yield-v1",
        "fast",
    )
    base_kwargs = {
        "profile_id": "oxygen-yield-v1",
        "fidelity": "fast",
        "code_version": "code-version",
        "data_digests_json": "data-digests-json",
    }

    assert selector_where("lunar_mare_low_ti", **base_kwargs) == (
        expected_where,
        expected_params,
    )
    assert selector_where("lunar_mare_low_ti", result_scope={}, **base_kwargs) == (
        expected_where,
        expected_params,
    )
    assert selector_where(
        "lunar_mare_low_ti",
        result_scope_json="{}",
        **base_kwargs,
    ) == (
        expected_where,
        expected_params,
    )

    scoped_where, scoped_params = selector_where(
        "lunar_mare_low_ti",
        result_scope={"effective_exposed_area_m2": "0.000314000"},
        **base_kwargs,
    )
    assert scoped_where == (
        "feedstock_id = ? AND result_scope = ? AND profile_id = ? AND fidelity = ?"
    )
    assert scoped_params == (
        "lunar_mare_low_ti",
        '{"effective_exposed_area_m2":"0.000314000"}',
        "oxygen-yield-v1",
        "fast",
    )


def test_idempotent_upsert_latest_wins(tmp_path) -> None:
    spec = _base_spec()
    store = ResultStore(tmp_path / "results.sqlite")
    store.store(spec, _scored(spec, candidate_id="old", oxygen=1.0), created_at="t1")
    store.store(spec, _scored(spec, candidate_id="new", oxygen=2.0), created_at="t2")

    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        row_count = conn.execute("SELECT count(*) FROM results").fetchone()[0]

    loaded = store.lookup(spec)
    assert row_count == 1
    assert loaded is not None
    assert loaded.candidate_id == "new"
    assert loaded.objectives is not None


def test_concurrent_same_key_writers_serialize_to_one_latest_row(tmp_path) -> None:
    spec = _base_spec()
    path = tmp_path / "results.sqlite"
    ResultStore(
        path,
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
        busy_timeout_ms=2000,
    ).initialize()
    start = threading.Event()
    errors: list[BaseException] = []

    def writer(candidate_id: str, oxygen: float, delay: float) -> None:
        try:
            local = ResultStore(
                path,
                current_code_version=spec.code_version,
                current_data_digests=spec.data_digests,
                busy_timeout_ms=2000,
            )
            assert start.wait(timeout=_RENDEZVOUS_TIMEOUT_S)
            time.sleep(delay)
            local.store(
                spec,
                _scored(spec, candidate_id=candidate_id, oxygen=oxygen),
                created_at=candidate_id,
            )
        except BaseException as exc:  # pragma: no cover - asserted by parent
            errors.append(exc)

    threads = [
        threading.Thread(target=writer, args=("writer-a", 1.0, 0.0)),
        threading.Thread(target=writer, args=("writer-b", 2.0, 0.02)),
    ]
    for thread in threads:
        thread.start()
    start.set()
    for thread in threads:
        thread.join(timeout=_RENDEZVOUS_TIMEOUT_S)

    with sqlite3.connect(path) as conn:
        row_count = conn.execute("SELECT count(*) FROM results").fetchone()[0]

    loaded = ResultStore(
        path,
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    ).lookup(spec)
    assert errors == []
    assert row_count == 1
    assert loaded is not None
    assert loaded.candidate_id in {"writer-a", "writer-b"}


def test_cross_process_same_key_writers_serialize_to_one_latest_row(tmp_path) -> None:
    spec = _base_spec()
    path = tmp_path / "results.sqlite"
    ResultStore(
        path,
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
        busy_timeout_ms=10000,
    ).initialize()
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Event()
    errors = ctx.Queue()
    writers = [
        ctx.Process(
            target=_process_same_key_store_writer,
            args=(
                str(path),
                _eval_spec_payload(spec),
                start,
                errors,
                "process-a",
                1.0,
                0.0,
            ),
        ),
        ctx.Process(
            target=_process_same_key_store_writer,
            args=(
                str(path),
                _eval_spec_payload(spec),
                start,
                errors,
                "process-b",
                2.0,
                0.02,
            ),
        ),
    ]
    for process in writers:
        process.start()
    start.set()
    for process in writers:
        process.join(timeout=30)

    failures: list[str] = []
    for process in writers:
        if process.exitcode != 0:
            failures.append(f"{process.name} exit={process.exitcode}")
    while True:
        try:
            failures.append(errors.get_nowait())
        except queue.Empty:
            break
    with sqlite3.connect(path) as conn:
        row_count = conn.execute("SELECT count(*) FROM results").fetchone()[0]

    loaded = ResultStore(
        path,
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    ).lookup(spec)
    assert failures == []
    assert row_count == 1
    assert loaded is not None
    assert loaded.candidate_id in {"process-a", "process-b"}


def test_result_store_write_lock_timeout_is_typed(tmp_path) -> None:
    spec = _base_spec()
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
        busy_timeout_ms=25,
        write_lock_timeout_ms=25,
    )

    with ResultStoreWriteLock(store.write_lock_path, timeout_ms=1000):
        with pytest.raises(ResultStoreWriteLockTimeout):
            store.store(spec, _scored(spec), created_at="blocked")


def test_lookup_fetch_and_selectors_miss_stale_corpus_rows(tmp_path) -> None:
    spec = _base_spec()
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )
    key = cache_key(spec)
    store.store(spec, _scored(spec), created_at="2026-01-01T00:00:00Z")

    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        conn.execute(
            "UPDATE results SET corpus_version = ? WHERE cache_key = ?",
            (f"{current_corpus_version()}-stale", key),
        )

    assert store.fetch(key) is None
    assert store.lookup(spec) is None
    assert store.query(
        spec.feedstock_id,
        profile_id=spec.profile_id,
        fidelity=spec.fidelity,
        code_version=spec.code_version,
        data_digests=spec.data_digests,
    ) == []
    assert store.best(
        spec.feedstock_id,
        profile_id=spec.profile_id,
        fidelity=spec.fidelity,
        code_version=spec.code_version,
        data_digests=spec.data_digests,
    ) is None


def test_pre_c2a_pressure_optimizer_rows_miss_after_corpus_bump(tmp_path) -> None:
    previous_corpus = "analytical-corpus-2026-07-31-vapour-rail-key-v2"
    assert previous_corpus not in interoperable_corpus_versions()
    spec = _base_spec()
    store = ResultStore(
        tmp_path / "pre-c2a-pressure.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )
    key = cache_key(spec)
    store.store(spec, _scored(spec), created_at="2026-11-18T00:00:00Z")

    with sqlite3.connect(tmp_path / "pre-c2a-pressure.sqlite") as conn:
        conn.execute(
            "UPDATE results SET corpus_version = ? WHERE cache_key = ?",
            (previous_corpus, key),
        )

    assert store.fetch(key) is None


def test_query_selector_is_code_and_data_fingerprint_neutral(tmp_path) -> None:
    current = _base_spec(recipe_id="current-recipe")
    wrong_profile = replace(current, recipe_id="wrong-profile", profile_id="other")
    wrong_fidelity = replace(current, recipe_id="wrong-fidelity", fidelity="full")
    stale_code = replace(current, recipe_id="stale-code", code_version="old-version")
    stale_data = replace(
        current,
        recipe_id="stale-data",
        data_digests={**current.data_digests, "profile": "old-profile-digest"},
    )
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=current.code_version,
        current_data_digests=current.data_digests,
    )

    for idx, spec in enumerate(
        (current, wrong_profile, wrong_fidelity, stale_code, stale_data)
    ):
        store.store(
            spec,
            _scored(spec, candidate_id=f"candidate-{idx}", oxygen=float(idx + 1)),
            created_at=f"t{idx}",
        )

    results = store.query(
        current.feedstock_id,
        profile_id=current.profile_id,
        fidelity=current.fidelity,
    )

    assert [result.candidate_id for result in results] == [
        "candidate-4",
        "candidate-3",
        "candidate-0",
    ]
    assert store.lookup(stale_code) is not None


def test_selector_reads_need_no_fingerprint_scope(tmp_path) -> None:
    stale = _base_spec(code_version="v1")
    current = replace(stale, recipe_id="current-recipe", code_version="v2")
    unscoped = ResultStore(tmp_path / "results.sqlite")
    unscoped.store(stale, _scored(stale, candidate_id="stale"), created_at="t1")

    assert [row.candidate_id for row in unscoped.query(stale.feedstock_id)] == [
        "stale"
    ]
    assert unscoped.best(stale.feedstock_id) is not None

    scoped = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=current.code_version,
        current_data_digests=current.data_digests,
    )

    assert [row.candidate_id for row in scoped.query(current.feedstock_id)] == [
        "stale"
    ]
    assert scoped.best(current.feedstock_id) is not None
    assert scoped.lookup(stale) is not None


def test_best_returns_best_feasible_with_deterministic_tie_break(tmp_path) -> None:
    spec_a = _base_spec(recipe_id="recipe-a")
    spec_b = replace(spec_a, recipe_id="recipe-b")
    spec_c = replace(spec_a, recipe_id="recipe-c")
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec_a.code_version,
        current_data_digests=spec_a.data_digests,
    )
    store.store(spec_a, _scored(spec_a, candidate_id="a", oxygen=5.0), created_at="t1")
    clean_margins = {
        "delivered_stream_purity": _margin(),
        "coating": _margin("coating", margin=math.inf, observed=math.inf),
    }
    store.store(
        spec_b,
        _scored(spec_b, candidate_id="b", oxygen=7.0, margins=clean_margins),
        created_at="t2",
    )
    store.store(spec_c, _infeasible(spec_c), created_at="t3")

    best = store.best(spec_a.feedstock_id, objective_metric="oxygen_kg")
    loaded_clean = store.lookup(spec_b)

    assert best is not None
    assert best.candidate_id == "b"
    assert loaded_clean is not None
    assert loaded_clean.feasibility_margins["coating"].margin == math.inf
    assert loaded_clean.feasibility_margins["coating"].observed == math.inf


def test_deserialize_legacy_coating_margin_defaults_non_authoritative() -> None:
    margins = _deserialize_margins(
        {
            "coating": {
                "gate": "coating",
                "feasible": True,
                "margin": 1.0,
                "threshold": {
                    "id": "coating-threshold",
                    "value": 1.0,
                    "units": "campaigns",
                    "source": "profile",
                    "source_ref": "legacy profile",
                },
                "observed": 2.0,
                "detail": "legacy coating margin",
            }
        }
    )

    assert margins["coating"].status == "warning"
    assert margins["coating"].authoritative is False
    assert margins["coating"].output_status == "status_bearing"


def test_fresh_authoritative_coating_margin_round_trips_authoritative(
    tmp_path,
) -> None:
    spec = _base_spec(recipe_id="fresh-authoritative-coating")
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )
    margins = {"coating": _margin("coating", margin=math.inf, observed=math.inf)}

    store.store(spec, _scored(spec, margins=margins), created_at="t1")
    loaded = store.lookup(spec)

    assert loaded is not None
    assert loaded.feasibility_margins["coating"].authoritative is True


def test_malformed_serialized_authority_strings_fail_closed() -> None:
    threshold = {
        "id": "coating-threshold",
        "value": 1.0,
        "units": "campaigns",
        "source": "profile",
        "source_ref": "profile",
    }

    for raw in ("False", "0", "bogus"):
        margins = _deserialize_margins(
            {
                "coating": {
                    "gate": "coating",
                    "feasible": True,
                    "margin": 1.0,
                    "threshold": threshold,
                    "observed": 2.0,
                    "detail": "coating margin",
                    "authoritative": raw,
                }
            }
        )
        assert margins["coating"].authoritative is False

        readout = _coating_readout(
            {
                "wall_deposit_kg_by_segment_species": {
                    "hot_wall": {"Fe": 0.05},
                },
                "campaigns_to_resinter": 20.0,
                "coating_authoritative": raw,
            }
        )
        assert readout["authoritative"] is False
        assert readout["status"] == "warning"


def _cached_coating_margin(
    authoritative: bool,
    status_payload: Mapping[str, object] | None,
) -> GateMargin:
    payload = {
        "gate": "coating",
        "feasible": True,
        "margin": 1.0,
        "threshold": {
            "id": "coating-threshold",
            "value": 1.0,
            "units": "campaigns",
            "source": "profile",
            "source_ref": "legacy profile",
        },
        "observed": 2.0,
        "detail": "cached coating margin",
        "status": "available" if authoritative else "warning",
        "authoritative": authoritative,
        "output_status": "authoritative" if authoritative else "status_bearing",
    }
    if status_payload is not None:
        payload["status_payload"] = status_payload
    return _deserialize_margins({"coating": payload})["coating"]


def _authoritative_carrier_record(species: str) -> dict[str, object]:
    """A vapour-carrier record that establishes authority for one species.

    Coating authority requires TWO axes: the alpha/sticking provenance these
    fixtures already supply, and vapour_carrier_authority_by_species, which is
    one of _WALL_DEPOSIT_AUTHORITY_PAYLOAD_KEYS. Supplying only the first left
    the rederivation correctly reporting
    "wall_deposit_vapour_carrier_authority_missing", so the tests below were
    asserting authority on a payload that no longer establishes it. Supplying
    the vapour axis here lets each test isolate the axis it is actually about
    rather than tripping over a second, unrelated gap.

    Shape follows vapour_carrier_authority_status: a value-kind pressure with an
    eligible flux, an authoritative verdict, a certification ceiling that is not
    "never", a validated status and a live flux.
    """
    return {
        "species_id": species,
        "pressure": {"kind": "value"},
        "flux": {"kind": "eligible"},
        "verdict_status": "authoritative",
        "certification_ceiling": "melts",
        "validation_status": "validated",
        "is_flux_active": True,
    }


def _wall_sticking_status_payload(species: str, *, cited: bool) -> dict[str, object]:
    return wall_deposit_sticking_authority_status(
        {"hot_wall": {species: 0.05}},
        {
            "vapour_carrier_authority_by_species": {
                species: _authoritative_carrier_record(species),
            },
            "alpha_s_provenance_by_species": {
                species: {
                    "hot_wall": {
                        "segment": "hot_wall",
                        "species": species,
                        "alpha_s": 0.02 if cited else 1.0,
                        "citation_status": "CITED" if cited else "UNCERTIFIED",
                        "status": "sourced" if cited else "proxy",
                        "output_status": (
                            "sourced_with_surface_proxy"
                            if cited
                            else "status_bearing"
                        ),
                    }
                }
            }
        },
    )


def _wall_pressure_refusal_status_payload() -> dict[str, object]:
    return wall_deposit_sticking_authority_status(
        {},
        {
            "wall_saturation_pressure_refusals_by_species": {
                "Mg": {
                    "hot_wall": {
                        "status": "refused",
                        "reason": "wall_saturation_pressure_out_of_domain",
                        "output_status": "status_bearing",
                        "wall_temperature_K": 1800.0,
                        "wall_saturation_pressure_pa": None,
                    }
                }
            }
        },
    )


def test_coating_margin_round_trip_uses_one_continuous_feasibility_rule() -> None:
    constraints = PhysicsConstraintSet()
    authority = _wall_sticking_status_payload("Fe", cited=True)

    for observed in (0.5, 20.0):
        fresh = constraints.coating_from_fouling_report(
            {
                **authority,
                "campaigns_to_resinter_total": observed,
                "authoritative_for_resinter": True,
                "output_status": "sourced_with_surface_proxy",
                "status_reason": "",
            }
        )
        loaded = _deserialize_margins(
            _serialize_margins({"coating": fresh})
        )["coating"]

        assert fresh.authoritative is loaded.authoritative is True
        assert fresh.feasible is loaded.feasible is True

    fresh_fail_closed = constraints.coating_from_fouling_report(
        {
            "campaigns_to_resinter_total": math.inf,
            "resinter_threshold_kg": None,
            "wall_deposit_kg_per_campaign": 0.5,
            "authoritative_for_resinter": False,
            "output_status": "non-authoritative-threshold",
            "status_reason": "resinter threshold is not grounded",
        }
    )
    loaded_fail_closed = _deserialize_margins(
        _serialize_margins({"coating": fresh_fail_closed})
    )["coating"]

    assert fresh_fail_closed.feasible is loaded_fail_closed.feasible is False


def test_store_refuses_a_feasible_row_that_never_earned_a_certification_field(
    tmp_path,
) -> None:
    """An OMITTED certification allowance must not read as permission.

    The gate was ``any(not allowed for allowed in certification_allowances)``,
    which fires when a carrier HONESTLY declares False and passes VACUOUSLY on
    an empty tuple. Every axis in collect_result_trust_carriers appends only
    when the value is not None, so an omitted field yields exactly that empty
    tuple. The detector detected honesty, not dishonesty.

    THE VECTOR IS AN ASYMMETRY BETWEEN TWO CARRIER SETS, which is why this is
    reachable without touching a private attribute. RunReference.__post_init__
    canonicalises from ITSELF AND ITS TRACE, so provenance asserted only on the
    product_summary never derives a certification and the reference stays bare.
    collect_result_trust_carriers, however, DOES read the product_summary -- so
    the row presents a backend name and an evidence class while carrying no
    allowance at all, and the sibling axes that would otherwise catch it
    (backend_name_non_authoritative, missing_evidence_class) are both satisfied.

    Verified by counterfactual: with the old any() this row is admitted with NO
    rejections at all.
    """
    spec = _base_spec()
    scored = replace(
        _scored(spec),
        run_reference=RunReference(
            status="ok",
            trace=_admissible_trace(),
            product_summary={
                "oxygen_kg": 10.0,
                "backend_name": "alphamelts",
                "evidence_class": "melts",
            },
        ),
    )
    store = ResultStore(tmp_path / "results.sqlite")

    with pytest.raises(ResultStoreWriteRejected) as exc_info:
        store.store(spec, scored, created_at="2026-06-01T00:00:00Z")

    # Named on purpose: asserting only that the write was rejected would also
    # pass on missing_evidence_class or backend_name_non_authoritative, and
    # both of those are satisfied here precisely so they cannot mask this one.
    assert "certification_forbidden" in exc_info.value.reasons
    assert store.lookup(spec) is None


def _certifying_alphamelts_result(
    spec: EvalSpec,
    trace: Mapping[str, object],
) -> ScoredResult:
    return replace(
        _scored(spec),
        run_reference=RunReference(
            status="ok",
            trace=dict(trace),
            product_summary={
                "oxygen_kg": 10.0,
                "backend_name": "alphamelts",
                "mass_closure": {"status": "closed", "mass_balance_error_pct": 0.0},
            },
            backend_name="alphamelts",
            backend_status="ok",
            backend_authoritative=True,
            evidence_class="melts",
        ),
    )


def test_store_refuses_consistent_fabricated_alphamelts_claim(tmp_path) -> None:
    """Authority fields that agree are not evidence that alphamelts ran.

    The omitted-field case is certification_forbidden. This row fills every
    authority field consistently and still never carries the adapter stamp.
    """
    spec = _base_spec()
    scored = _certifying_alphamelts_result(
        spec,
        _admissible_trace(
            {
                "backend_name": "alphamelts",
                "backend_status": "ok",
                "backend_authoritative": True,
            }
        ),
    )
    store = ResultStore(tmp_path / "results.sqlite")

    with pytest.raises(ResultStoreWriteRejected) as exc_info:
        store.store(spec, scored, created_at="2026-06-01T00:00:00Z")

    assert "real_engine_producer_stamp_missing" in exc_info.value.reasons
    assert "certification_forbidden" not in exc_info.value.reasons
    assert store.lookup(spec) is None


def test_store_accepts_alphamelts_claim_bound_to_adapter_stamp(tmp_path) -> None:
    spec = _base_spec()
    scored = _certifying_alphamelts_result(
        spec,
        _admissible_trace(
            {
                "backend_name": "alphamelts",
                "engine_version": _HONEST_ADAPTER_ENGINE_VERSION,
                "diagnostics": {
                    "backend_name": "alphamelts",
                    "engine_version": _HONEST_ADAPTER_ENGINE_VERSION,
                },
            }
        ),
    )
    store = ResultStore(tmp_path / "results.sqlite")

    store.store(spec, scored, created_at="2026-06-01T00:00:00Z")

    loaded = store.lookup(spec)
    assert loaded is not None
    assert loaded.run_reference is not None
    assert loaded.run_reference.trace["diagnostics"] == {
        "backend_name": "alphamelts",
        "engine_version": _HONEST_ADAPTER_ENGINE_VERSION,
    }


@pytest.mark.parametrize("engine_version", ("unavailable", "unknown", "", "  "))
def test_store_refuses_sentinel_engine_version_as_unbound(
    tmp_path,
    engine_version: str,
) -> None:
    spec = _base_spec()
    scored = _certifying_alphamelts_result(
        spec,
        _admissible_trace(
            {
                "backend_name": "alphamelts",
                "engine_version": engine_version,
                "diagnostics": {
                    "backend_name": "alphamelts",
                    "engine_version": engine_version,
                },
            }
        ),
    )
    store = ResultStore(tmp_path / "results.sqlite")

    with pytest.raises(ResultStoreWriteRejected) as exc_info:
        store.store(spec, scored, created_at="2026-06-01T00:00:00Z")

    assert "real_engine_producer_stamp_unbound" in exc_info.value.reasons
    assert store.lookup(spec) is None


def test_store_refuses_stamp_from_a_different_engine(tmp_path) -> None:
    spec = _base_spec()
    scored = _certifying_alphamelts_result(
        spec,
        _admissible_trace(
            {
                "backend_name": "alphamelts",
                "diagnostics": {
                    "backend_name": "magemin",
                    "engine_version": "MAGEMin 1.7.0",
                },
            }
        ),
    )
    store = ResultStore(tmp_path / "results.sqlite")

    with pytest.raises(ResultStoreWriteRejected) as exc_info:
        store.store(spec, scored, created_at="2026-06-01T00:00:00Z")

    assert (
        "real_engine_producer_stamp_disagreement:magemin"
        in exc_info.value.reasons
    )
    assert store.lookup(spec) is None


def test_cached_coating_margin_authority_rederives_stale_false_from_status_payload() -> None:
    margin = _cached_coating_margin(
        False,
        _wall_sticking_status_payload("Fe", cited=True),
    )

    assert margin.authoritative is True
    assert margin.status == "available"
    assert margin.output_status == "sourced_with_surface_proxy"
    assert margin.status_reason == ""


def test_cached_coating_margin_authority_rederives_from_status_payload() -> None:
    wall = {"hot_wall": {"K": 0.05}}
    margins = _deserialize_margins(
        {
            "coating": {
                "gate": "coating",
                "feasible": True,
                "margin": 1.0,
                "threshold": {
                    "id": "coating-threshold",
                    "value": 1.0,
                    "units": "campaigns",
                    "source": "profile",
                    "source_ref": "legacy profile",
                },
                "observed": 2.0,
                "detail": "cached coating margin",
                "status": "available",
                "authoritative": True,
                "output_status": "authoritative",
                "status_payload": wall_deposit_sticking_authority_status(
                    wall,
                    {
                        "alpha_s_provenance_by_species": {
                            "K": {
                                "hot_wall": {
                                    "segment": "hot_wall",
                                    "species": "K",
                                    "alpha_s": 1.0,
                                    "citation_status": "UNCERTIFIED",
                                    "status": "proxy",
                                    "output_status": "status_bearing",
                                }
                            }
                        }
                    },
                ),
            }
        }
    )

    assert margins["coating"].authoritative is False
    assert margins["coating"].status == "warning"
    assert margins["coating"].output_status == "status_bearing"


def test_cached_coating_margin_positive_deposit_without_grounding_fails_closed() -> None:
    margin = _cached_coating_margin(
        True,
        {
            "authoritative": True,
            "authoritative_for_deposit_mass": True,
            "authoritative_for_coating": True,
            "authoritative_for_resinter": True,
            "output_status": "authoritative",
            "deposited_species": ["K"],
            "uncertified_alpha_species": [],
            # The vapour axis is established so the ALPHA gap is what this test
            # isolates; without it the rederivation reports the vapour axis
            # instead and the test stops being about missing grounding.
            "vapour_carrier_authority_by_species": {
                "K": _authoritative_carrier_record("K"),
            },
        },
    )

    assert margin.authoritative is False
    assert margin.status == "warning"
    assert margin.output_status == "status_bearing"
    assert "provenance is missing" in margin.status_reason


def test_cached_coating_margin_grounded_true_cached_true_stays_true() -> None:
    margin = _cached_coating_margin(
        True,
        _wall_sticking_status_payload("Fe", cited=True),
    )

    assert margin.authoritative is True
    assert margin.status == "available"
    assert margin.output_status == "sourced_with_surface_proxy"


def test_cached_coating_margin_zero_deposit_keeps_cached_authority() -> None:
    margin = _cached_coating_margin(
        False,
        wall_deposit_sticking_authority_status({}, {}),
    )

    assert margin.authoritative is False
    assert margin.status == "warning"
    assert margin.output_status == "status_bearing"


def test_cached_coating_margin_zero_deposit_refusal_rederives_stale_true() -> None:
    margin = _cached_coating_margin(
        True,
        _wall_pressure_refusal_status_payload(),
    )

    assert margin.authoritative is False
    assert margin.status == "warning"
    assert margin.output_status == "status_bearing"
    assert "not physical evidence of zero deposition" in margin.status_reason


def test_cached_product_summary_provenance_overrides_stale_true_bool(tmp_path) -> None:
    spec = _base_spec(recipe_id="cached-stale-coating-authority")
    wall = {"hot_wall": {"K": 0.05}}
    summary = {
        "wall_deposit_kg_by_segment_species": wall,
        "campaigns_to_resinter": 20.0,
        "coating_status": "available",
        "coating_authoritative": True,
        "coating_output_status": "authoritative",
        "wall_deposit_sticking_authority": wall_deposit_sticking_authority_status(
            wall,
            {
                "alpha_s_provenance_by_species": {
                    "K": {
                        "hot_wall": {
                            "segment": "hot_wall",
                            "species": "K",
                            "alpha_s": 1.0,
                            "citation_status": "UNCERTIFIED",
                            "status": "proxy",
                            "output_status": "status_bearing",
                        }
                    }
                }
            },
        ),
    }
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )

    store.store(spec, _scored(spec, product_summary=summary), created_at="t1")
    loaded = store.lookup(spec)

    assert loaded is not None
    assert loaded.run_reference is not None
    assert loaded.run_reference.product_summary["coating_status"] == "warning"
    assert loaded.run_reference.product_summary["coating_authoritative"] is False
    assert loaded.run_reference.product_summary["coating_output_status"] == "status_bearing"


def test_cached_zero_deposit_refusal_overrides_stale_true_summary(tmp_path) -> None:
    spec = _base_spec(recipe_id="cached-zero-deposit-refusal")
    summary = {
        "wall_deposit_kg_by_segment_species": {
            "hot_wall": {"Mg": 0.0},
        },
        "campaigns_to_resinter": "infinite",
        "coating_status": "available",
        "coating_authoritative": True,
        "coating_output_status": "authoritative",
        "wall_deposit_sticking_authority": _wall_pressure_refusal_status_payload(),
    }
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )

    store.store(spec, _scored(spec, product_summary=summary), created_at="t1")
    loaded = store.lookup(spec)

    assert loaded is not None
    assert loaded.run_reference is not None
    loaded_summary = loaded.run_reference.product_summary
    assert loaded_summary["coating_status"] == "warning"
    assert loaded_summary["coating_authoritative"] is False
    assert loaded_summary["coating_output_status"] == "status_bearing"
    assert loaded_summary["wall_deposit_sticking_authority"][
        "wall_saturation_pressure_refused_species"
    ] == ["Mg"]


def test_best_defaults_to_profile_primary_and_honors_direction(tmp_path) -> None:
    spec_a = _base_spec(recipe_id="recipe-a")
    spec_b = replace(spec_a, recipe_id="recipe-b")
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec_a.code_version,
        current_data_digests=spec_a.data_digests,
    )
    store.store(
        spec_a,
        _scored(
            spec_a,
            candidate_id="low-oxygen-low-energy",
            objectives=ObjectiveVector(
                (
                    ObjectiveValue("energy_kWh", "minimize", 1.0, "kWh", ordinal=1),
                    ObjectiveValue("oxygen_kg", "maximize", 5.0, "kg", ordinal=0),
                )
            ),
        ),
        created_at="t1",
    )
    store.store(
        spec_b,
        _scored(
            spec_b,
            candidate_id="high-oxygen-high-energy",
            objectives=ObjectiveVector(
                (
                    ObjectiveValue("energy_kWh", "minimize", 9.0, "kWh", ordinal=1),
                    ObjectiveValue("oxygen_kg", "maximize", 8.0, "kg", ordinal=0),
                )
            ),
        ),
        created_at="t2",
    )

    default_best = store.best(spec_a.feedstock_id)
    explicit_energy_best = store.best(spec_a.feedstock_id, objective_metric="energy_kWh")
    explicit_scoped_energy_best = store.best(
        spec_a.feedstock_id,
        objective_metric=ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC,
    )

    assert default_best is not None
    assert default_best.candidate_id == "high-oxygen-high-energy"
    assert explicit_energy_best is not None
    assert explicit_energy_best.candidate_id == "low-oxygen-low-energy"
    assert explicit_scoped_energy_best is not None
    assert explicit_scoped_energy_best.candidate_id == "low-oxygen-low-energy"


def test_unknown_objective_sense_raises_at_construction_and_deserialization(tmp_path) -> None:
    spec = _base_spec()
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )
    with pytest.raises(ValueError, match="objective sense"):
        ObjectiveValue("oxygen_kg", "sideways", 1.0, "kg", ordinal=0)

    store.store(spec, _scored(spec), created_at="t1")
    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        conn.execute(
            "UPDATE results SET objectives = ? WHERE cache_key = ?",
            (
                '[{"metric":"oxygen_kg","sense":"sideways","value":1.0,"units":"kg","ordinal":0}]',
                cache_key(spec),
            ),
        )

    with pytest.raises(ValueError, match="objective sense"):
        store.lookup(spec)

    with sqlite3.connect(tmp_path / "results.sqlite") as conn:
        conn.execute(
            "UPDATE results SET objectives = ? WHERE cache_key = ?",
            (
                '[{"metric":"oxygen_kg","value":1.0,"units":"kg","ordinal":0}]',
                cache_key(spec),
            ),
        )

    with pytest.raises(ValueError, match="objective sense"):
        store.lookup(spec)


def test_wal_busy_timeout_supports_concurrent_reader_and_writer(tmp_path) -> None:
    spec = _base_spec(recipe_id="seed")
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
        busy_timeout_ms=2000,
    )
    store.store(spec, _scored(spec, candidate_id="seed"), created_at="t0")
    errors: list[BaseException] = []
    start = threading.Event()

    def writer() -> None:
        try:
            start.wait()
            for idx in range(20):
                next_spec = replace(spec, recipe_id=f"writer-{idx}")
                store.store(
                    next_spec,
                    _scored(next_spec, candidate_id=f"writer-{idx}", oxygen=idx),
                    created_at=f"tw{idx}",
                )
        except BaseException as exc:  # pragma: no cover - asserted in parent thread
            errors.append(exc)

    def reader() -> None:
        try:
            start.wait()
            for _ in range(40):
                store.query(spec.feedstock_id, profile_id=spec.profile_id, fidelity=spec.fidelity)
        except BaseException as exc:  # pragma: no cover - asserted in parent thread
            errors.append(exc)

    threads = [threading.Thread(target=writer), threading.Thread(target=reader)]
    for thread in threads:
        thread.start()
    start.set()
    for thread in threads:
        thread.join(timeout=5)

    assert errors == []
    assert store.best(spec.feedstock_id, objective_metric="oxygen_kg") is not None


def test_cross_process_writers_and_reader_are_serialized_without_lost_rows(tmp_path) -> None:
    spec = _base_spec(recipe_id="seed")
    path = tmp_path / "results.sqlite"
    ResultStore(
        path,
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
        busy_timeout_ms=10000,
    ).initialize()
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Event()
    errors = ctx.Queue()
    writers = [
        ctx.Process(
            target=_process_store_writer,
            args=(str(path), _eval_spec_payload(spec), start, errors, worker_idx * 10, 6),
        )
        for worker_idx in range(3)
    ]
    reader = ctx.Process(
        target=_process_store_reader,
        args=(str(path), _eval_spec_payload(spec), start, errors, 20),
    )
    processes = [*writers, reader]

    for process in processes:
        process.start()
    start.set()
    for process in processes:
        process.join(timeout=30)

    failures: list[str] = []
    for process in processes:
        if process.exitcode != 0:
            failures.append(f"{process.name} exit={process.exitcode}")
    while True:
        try:
            failures.append(errors.get_nowait())
        except queue.Empty:
            break

    store = ResultStore(
        path,
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )
    rows = store.query(spec.feedstock_id, profile_id=spec.profile_id, fidelity=spec.fidelity)

    assert failures == []
    assert {row.candidate_id for row in rows} == {
        f"process-{idx}"
        for worker_idx in range(3)
        for idx in range(worker_idx * 10, worker_idx * 10 + 6)
    }


def test_schema_version_stamped_and_migration_smoke(tmp_path) -> None:
    path = tmp_path / "results.sqlite"
    store = ResultStore(path)
    assert store.schema_version == SCHEMA_VERSION

    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE store_meta SET value = '0' WHERE key = 'schema_version'"
        )

    migrated = ResultStore(path)
    assert migrated.schema_version == SCHEMA_VERSION


def test_v2_store_migrates_result_scope_column_before_selector_index(tmp_path) -> None:
    path = tmp_path / "old-v2.sqlite"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE store_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            INSERT INTO store_meta(key, value) VALUES ('schema_version', '2');
            CREATE TABLE results (
                cache_key TEXT PRIMARY KEY,
                feedstock_id TEXT NOT NULL,
                recipe_id TEXT NOT NULL,
                profile_id TEXT NOT NULL,
                fidelity TEXT NOT NULL,
                code_version TEXT NOT NULL,
                data_digests TEXT NOT NULL,
                feasible INTEGER NOT NULL CHECK (feasible IN (0, 1)),
                failure_category TEXT,
                objectives TEXT NOT NULL,
                feasibility_margins TEXT NOT NULL,
                failing_gates TEXT NOT NULL,
                candidate_id TEXT,
                result_blob TEXT NOT NULL,
                run_reference TEXT NOT NULL,
                eval_spec TEXT NOT NULL,
                notes TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE objective_values (
                cache_key TEXT NOT NULL,
                metric TEXT NOT NULL,
                sense TEXT NOT NULL CHECK (sense IN ('minimize', 'maximize')),
                value REAL NOT NULL,
                units TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                PRIMARY KEY (cache_key, metric),
                FOREIGN KEY (cache_key) REFERENCES results(cache_key)
                    ON DELETE CASCADE
            );
            CREATE INDEX idx_results_current_selector
                ON results(feedstock_id, profile_id, fidelity, code_version, data_digests);
            """
        )

    migrated = ResultStore(path)

    assert migrated.schema_version == SCHEMA_VERSION
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(results)")}
        index_columns = [
            row[2]
            for row in conn.execute("PRAGMA index_info(idx_results_current_selector)")
        ]
    assert "result_scope" in columns
    assert "corpus_version" in columns
    assert index_columns == [
        "feedstock_id",
        "profile_id",
        "fidelity",
        "result_scope",
        "corpus_version",
    ]


def test_v3_store_migrates_corpus_version_once_without_rewriting_payloads(
    tmp_path,
) -> None:
    path = tmp_path / "old-v3.sqlite"
    legacy_payloads = {
        "data_digests": '{"feedstocks":"legacy-feedstock","profile":"legacy-profile"}',
        "result_scope": '{"legacy_scope":"kept"}',
        "objectives": '[{"metric":"oxygen_kg","sense":"maximize","value":1.0,"units":"kg","ordinal":0}]',
        "feasibility_margins": '{"mass_balance":{"status":"legacy"}}',
        "failing_gates": '["legacy_gate"]',
        "result_blob": '{"trace":["byte","unchanged"]}',
        "run_reference": '{"status":"ok","backend_status":"ok"}',
        "eval_spec": '{"recipe_id":"legacy-recipe","nested":{"order":["kept"]}}',
        "notes": '["legacy note"]',
    }
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE store_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            INSERT INTO store_meta(key, value) VALUES ('schema_version', '3');
            CREATE TABLE results (
                cache_key TEXT PRIMARY KEY,
                feedstock_id TEXT NOT NULL,
                recipe_id TEXT NOT NULL,
                profile_id TEXT NOT NULL,
                fidelity TEXT NOT NULL,
                code_version TEXT NOT NULL,
                data_digests TEXT NOT NULL,
                result_scope TEXT NOT NULL DEFAULT '{}',
                feasible INTEGER NOT NULL CHECK (feasible IN (0, 1)),
                failure_category TEXT,
                objectives TEXT NOT NULL,
                feasibility_margins TEXT NOT NULL,
                failing_gates TEXT NOT NULL,
                candidate_id TEXT,
                result_blob TEXT NOT NULL,
                run_reference TEXT NOT NULL,
                eval_spec TEXT NOT NULL,
                notes TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE objective_values (
                cache_key TEXT NOT NULL,
                metric TEXT NOT NULL,
                sense TEXT NOT NULL CHECK (sense IN ('minimize', 'maximize')),
                value REAL NOT NULL,
                units TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                PRIMARY KEY (cache_key, metric),
                FOREIGN KEY (cache_key) REFERENCES results(cache_key)
                    ON DELETE CASCADE
            );
            """
        )
        conn.execute(
            """
            INSERT INTO results (
                cache_key, feedstock_id, recipe_id, profile_id, fidelity,
                code_version, data_digests, result_scope, feasible,
                failure_category, objectives, feasibility_margins, failing_gates,
                candidate_id, result_blob, run_reference, eval_spec, notes,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "legacy-cache-key",
                "lunar_mare_low_ti",
                "legacy-recipe",
                "oxygen-yield-v1",
                "fast",
                "legacy-code",
                legacy_payloads["data_digests"],
                legacy_payloads["result_scope"],
                1,
                None,
                legacy_payloads["objectives"],
                legacy_payloads["feasibility_margins"],
                legacy_payloads["failing_gates"],
                "legacy-candidate",
                legacy_payloads["result_blob"],
                legacy_payloads["run_reference"],
                legacy_payloads["eval_spec"],
                legacy_payloads["notes"],
                "2026-06-01T00:00:00Z",
            ),
        )
        conn.execute(
            """
            INSERT INTO objective_values(cache_key, metric, sense, value, units, ordinal)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("legacy-cache-key", "oxygen_kg", "maximize", 1.0, "kg", 0),
        )

    assert ResultStore(path).schema_version == SCHEMA_VERSION
    assert ResultStore(path).schema_version == SCHEMA_VERSION

    with sqlite3.connect(path) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(results)")]
        objective_columns = {
            row[1]: row for row in conn.execute("PRAGMA table_info(objective_values)")
        }
        row = conn.execute(
            """
            SELECT corpus_version, data_digests, result_scope, objectives,
                   feasibility_margins, failing_gates, result_blob,
                   run_reference, eval_spec, notes
            FROM results
            WHERE cache_key = 'legacy-cache-key'
            """
        ).fetchone()
        objective_row = conn.execute(
            """
            SELECT value, value_status
            FROM objective_values
            WHERE cache_key = 'legacy-cache-key' AND metric = 'oxygen_kg'
            """
        ).fetchone()

    assert columns.count("corpus_version") == 1
    assert objective_columns["value"][3] == 0
    assert "value_status" in objective_columns
    assert objective_row == (1.0, "available")
    assert row[0] is None
    assert {
        "data_digests": row[1],
        "result_scope": row[2],
        "objectives": row[3],
        "feasibility_margins": row[4],
        "failing_gates": row[5],
        "result_blob": row[6],
        "run_reference": row[7],
        "eval_spec": row[8],
        "notes": row[9],
    } == legacy_payloads


def test_v4_store_migrates_objective_values_to_nullable_value_status(
    tmp_path,
) -> None:
    path = tmp_path / "old-v4.sqlite"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE store_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            INSERT INTO store_meta(key, value) VALUES ('schema_version', '4');
            CREATE TABLE results (
                cache_key TEXT PRIMARY KEY,
                feedstock_id TEXT NOT NULL,
                recipe_id TEXT NOT NULL,
                profile_id TEXT NOT NULL,
                fidelity TEXT NOT NULL,
                code_version TEXT NOT NULL,
                corpus_version TEXT,
                data_digests TEXT NOT NULL,
                result_scope TEXT NOT NULL DEFAULT '{}',
                feasible INTEGER NOT NULL CHECK (feasible IN (0, 1)),
                failure_category TEXT,
                objectives TEXT NOT NULL,
                feasibility_margins TEXT NOT NULL,
                failing_gates TEXT NOT NULL,
                candidate_id TEXT,
                result_blob TEXT NOT NULL,
                run_reference TEXT NOT NULL,
                eval_spec TEXT NOT NULL,
                notes TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE objective_values (
                cache_key TEXT NOT NULL,
                metric TEXT NOT NULL,
                sense TEXT NOT NULL CHECK (sense IN ('minimize', 'maximize')),
                value REAL NOT NULL,
                units TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                PRIMARY KEY (cache_key, metric),
                FOREIGN KEY (cache_key) REFERENCES results(cache_key)
                    ON DELETE CASCADE
            );
            """
        )
        conn.execute(
            """
            INSERT INTO results (
                cache_key, feedstock_id, recipe_id, profile_id, fidelity,
                code_version, corpus_version, data_digests, result_scope, feasible,
                failure_category, objectives, feasibility_margins, failing_gates,
                candidate_id, result_blob, run_reference, eval_spec, notes,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "legacy-v4-cache-key",
                "lunar_mare_low_ti",
                "legacy-recipe",
                "oxygen-yield-v1",
                "fast",
                "legacy-code",
                "legacy-corpus",
                '{"feedstocks":"legacy-feedstock","profile":"legacy-profile"}',
                "{}",
                1,
                None,
                '[{"metric":"oxygen_kg","sense":"maximize","value":1.0,"units":"kg","ordinal":0}]',
                '{"mass_balance":{"status":"legacy"}}',
                "[]",
                "legacy-v4-candidate",
                '{"trace":["byte","unchanged"]}',
                '{"status":"ok","backend_status":"ok"}',
                '{"recipe_id":"legacy-recipe"}',
                "[]",
                "2026-07-01T00:00:00Z",
            ),
        )
        conn.execute(
            """
            INSERT INTO objective_values(cache_key, metric, sense, value, units, ordinal)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("legacy-v4-cache-key", "oxygen_kg", "maximize", 1.0, "kg", 0),
        )

    migrated = ResultStore(path)

    assert migrated.schema_version == SCHEMA_VERSION
    with sqlite3.connect(path) as conn:
        objective_columns = {
            row[1]: row for row in conn.execute("PRAGMA table_info(objective_values)")
        }
        objective_row = conn.execute(
            """
            SELECT value, value_status
            FROM objective_values
            WHERE cache_key = 'legacy-v4-cache-key' AND metric = 'oxygen_kg'
            """
        ).fetchone()
        result_row = conn.execute(
            """
            SELECT corpus_version, result_blob
            FROM results
            WHERE cache_key = 'legacy-v4-cache-key'
            """
        ).fetchone()

    assert objective_columns["value"][3] == 0
    assert "value_status" in objective_columns
    assert objective_row == (1.0, "available")
    assert result_row == ("legacy-corpus", '{"trace":["byte","unchanged"]}')


def test_unavailable_coating_verdict_is_excluded_from_best(tmp_path) -> None:
    """(c) An unavailable coating row is never feasible and is not best()."""

    spec = _base_spec(recipe_id="unavailable-coating")
    db_path = tmp_path / "results.sqlite"
    store = ResultStore(
        db_path,
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )
    store.store(
        spec,
        _scored(
            spec,
            margins={
                "delivered_stream_purity": _margin(),
                "coating": _coating_margin(feasible=True),
            },
        ),
        created_at="2026-06-18T00:00:00Z",
    )

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT feasibility_margins FROM results WHERE cache_key = ?",
            (cache_key(spec),),
        ).fetchone()
        assert row is not None
        margins = json.loads(row[0])
        legacy = margins["coating"]
        legacy["status"] = "unavailable"
        legacy["output_status"] = "status_bearing"
        legacy["status_reason"] = "wall saturation pressure refused"
        legacy.pop("observed", None)
        legacy.pop("status_payload", None)
        conn.execute(
            "UPDATE results SET feasibility_margins = ?, feasible = 1, failing_gates = ? "
            "WHERE cache_key = ?",
            (json.dumps(margins), json.dumps([]), cache_key(spec)),
        )

    loaded = store.lookup(spec)

    assert loaded is not None
    coating = loaded.feasibility_margins["coating"]
    assert coating.status == "unavailable"
    assert coating.feasible is False
    assert coating.authoritative is False
    assert coating.status_payload["coating_verdict"] == "unavailable"
    assert loaded.feasible is False
    assert store.best(spec.feedstock_id, objective_metric="oxygen_kg") is None
