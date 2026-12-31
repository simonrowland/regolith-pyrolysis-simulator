"""SQLite/WAL result store for recipe optimizer evaluations.

Selector reads require an explicit current code/data scope from the caller;
stored rows never define "current". The store supports concurrent readers and
serializes writers with one timeout-bounded process/thread lock around the
write transaction. Concurrent writes to the same cache key use SQLite
ON CONFLICT last-writer-wins semantics because the cache row is a materialized
latest result for that EvalSpec, not an append-only audit log.
"""

from __future__ import annotations

from collections.abc import Mapping as MappingABC, Sequence as SequenceABC
from dataclasses import MISSING, fields, replace
import errno
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
import warnings
from typing import Any, Mapping, Sequence

from simulator.corpus_version import current_corpus_version
from simulator.chemistry.kernel.dto import DEGRADING_INTENT_RESULT_STATUSES
from simulator.diagnostics import (
    coating_summary_with_grounded_authority,
    wall_deposit_sticking_authority_status,
)
from simulator.wall_deposit_availability import wall_deposit_figure_availability
from simulator.optimize.canonical import canonical_json_dumps, normalize_canonical_value
from simulator.optimize.evalspec import (
    EvalSpec,
    PrefixEvalSpec,
    cache_key,
)
from simulator.optimize.evaluate import (
    FailureCategory,
    MASS_BALANCE_ABORT_PCT,
    RunReference,
    ScoredResult,
)
from simulator.optimize.objective import (
    ObjectiveValue,
    ObjectiveVector,
    canonical_objective_metric,
    normalize_objective_sense,
    objective_metric_aliases,
)
from simulator.optimize.physics import (
    GateMargin,
    ThresholdSpec,
)
from simulator.backend_names import (
    ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
    LEGACY_ANALYTICAL_BACKEND_DIAGNOSTIC_TOKEN,
    canonical_backend_name,
)
from simulator.fidelity_vocabulary import backend_evidence_authority_rejection
from simulator.optimize.result_scope import result_scope_json, selector_where
from simulator.optimize.result_trust import (
    ResultTrustCarriers,
    carrier_backend_status as _extract_backend_status,
    collect_result_trust_carriers,
    real_engine_producer_stamp_rejections,
    result_trust_carriers as _admission_carriers,
)

SCHEMA_VERSION = 6
OBJECTIVE_EVIDENCE_SCHEMA_VERSION = 1
DEFAULT_BUSY_TIMEOUT_MS = 30000
WRITE_RETRY_ATTEMPTS = 8
WRITE_RETRY_BASE_DELAY_S = 0.05
APPROXIMATE_REDUCED_REAL_CACHE_STATES = frozenset(
    {"cached_interpolated", "cached_physics_bucket"}
)
READ_COMPATIBILITY_REJECTION_NOTE_PREFIX = (
    "result_store_read_compatibility_rejections:"
)
_RESULT_BLOB_ENVELOPE_KEY = "__optimizer_result_store_envelope_v1__"
_RESULT_BLOB_SHARED_STATUS_PAYLOADS_KEY = "shared_status_payloads"
_SHARED_STATUS_PAYLOAD_REF_KEY = "__optimizer_result_store_ref_v1__"
_SHARED_COATING_RECORD_FIELDS = frozenset({"authority", "flags"})
_COATING_RECORD_LIST_FIELDS = frozenset({
    "coating_warning_flags",
    "coating_violation_reasons",
})

__all__ = [
    "DEFAULT_BUSY_TIMEOUT_MS",
    "SCHEMA_VERSION",
    "ResultStore",
    "ResultStoreSchemaError",
    "ResultStoreWriteLock",
    "ResultStoreWriteLockTimeout",
    "ResultStoreWriteRejected",
    "ResultsStore",
    "selector_where",
]


class ResultStoreSchemaError(RuntimeError):
    """Raised when an optimizer result-store schema is unsupported."""


class ResultStoreWriteLockTimeout(TimeoutError):
    """Raised when the optimizer store write lock cannot be acquired in time."""

    def __init__(self, lock_path: str | Path, timeout_ms: int) -> None:
        self.lock_path = Path(lock_path)
        self.timeout_ms = int(timeout_ms)
        super().__init__(
            "optimizer result-store write lock timed out: "
            f"path={self.lock_path} timeout_ms={self.timeout_ms}"
        )


class ResultStoreWriteRejected(ValueError):
    """Raised when a result is not admissible for authoritative cache writes."""

    def __init__(self, reasons: Sequence[str]) -> None:
        self.reasons = tuple(dict.fromkeys(str(reason) for reason in reasons))
        super().__init__(
            "result store write rejected: " + ", ".join(self.reasons)
        )


_ACTIVE_LOCK_PATHS: set[Path] = set()
_ACTIVE_LOCK_PATHS_GUARD = threading.Lock()


class ResultStoreWriteLock:
    """Timeout-bounded exclusive file lock for optimizer store write commits."""

    def __init__(self, path: str | Path, *, timeout_ms: int) -> None:
        self.path = Path(path)
        self.timeout_ms = int(timeout_ms)
        self._handle: Any = None
        self._claimed_path: Path | None = None

    def __enter__(self) -> "ResultStoreWriteLock":
        deadline = time.monotonic() + max(self.timeout_ms, 0) / 1000
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+", encoding="utf-8")
        resolved_path = self.path.resolve()
        while True:
            if self._claim_process_path(resolved_path):
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    self._release_process_path()
                    if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                        handle.close()
                        raise
                else:
                    self._handle = handle
                    handle.seek(0)
                    handle.truncate()
                    handle.write(f"pid={os.getpid()} acquired_at={time.time():.6f}\n")
                    handle.flush()
                    return self
            now = time.monotonic()
            if now >= deadline:
                handle.close()
                raise ResultStoreWriteLockTimeout(self.path, self.timeout_ms)
            time.sleep(min(0.05, max(deadline - now, 0.001)))

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        handle = self._handle
        self._handle = None
        try:
            if handle is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            if handle is not None:
                handle.close()
            self._release_process_path()

    def _claim_process_path(self, resolved_path: Path) -> bool:
        with _ACTIVE_LOCK_PATHS_GUARD:
            if resolved_path in _ACTIVE_LOCK_PATHS:
                return False
            _ACTIVE_LOCK_PATHS.add(resolved_path)
            self._claimed_path = resolved_path
            return True

    def _release_process_path(self) -> None:
        claimed_path = self._claimed_path
        if claimed_path is None:
            return
        with _ACTIVE_LOCK_PATHS_GUARD:
            _ACTIVE_LOCK_PATHS.discard(claimed_path)
        self._claimed_path = None


class ResultStore:
    """Persistent SHA-256-keyed optimizer run store.

    Selector reads are scoped only to caller-declared current code/data
    provenance. Exact lookup remains keyed solely by EvalSpec.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        current_code_version: str | None = None,
        current_data_digests: Mapping[str, str] | None = None,
        current_result_scope: Mapping[str, Any] | None = None,
        code_version: str | None = None,
        data_digests: Mapping[str, str] | None = None,
        result_scope: Mapping[str, Any] | None = None,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        write_lock_path: str | Path | None = None,
        write_lock_timeout_ms: int | None = None,
    ) -> None:
        if code_version is not None:
            if current_code_version is not None and current_code_version != code_version:
                raise ValueError("current_code_version conflicts with code_version")
            current_code_version = code_version
        if data_digests is not None:
            current_data_digests_json = _canonical_json(data_digests)
            if (
                current_data_digests is not None
                and _canonical_json(current_data_digests) != current_data_digests_json
            ):
                raise ValueError("current_data_digests conflicts with data_digests")
            current_data_digests = data_digests
        if result_scope is not None:
            if (
                current_result_scope is not None
                and _canonical_json(current_result_scope) != _canonical_json(result_scope)
            ):
                raise ValueError("current_result_scope conflicts with result_scope")
            current_result_scope = result_scope
        self.path = Path(path)
        self.busy_timeout_ms = int(busy_timeout_ms)
        self.write_lock_path = (
            Path(write_lock_path)
            if write_lock_path is not None
            else self.path.with_name(f"{self.path.name}.write.lock")
        )
        self.write_lock_timeout_ms = (
            int(write_lock_timeout_ms)
            if write_lock_timeout_ms is not None
            else self.busy_timeout_ms
        )
        self._scope_code_version = current_code_version
        self._scope_data_digests_json = (
            _canonical_json(current_data_digests)
            if current_data_digests is not None
            else None
        )
        self._scope_result_scope_json = _canonical_json(current_result_scope or {})
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    def initialize(self) -> None:
        self._execute_write(self._initialize)

    def write_lock(self) -> ResultStoreWriteLock:
        return ResultStoreWriteLock(
            self.write_lock_path,
            timeout_ms=self.write_lock_timeout_ms,
        )

    @property
    def schema_version(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM store_meta WHERE key = 'schema_version'"
            ).fetchone()
        return int(row["value"])

    def set_current_scope(
        self,
        *,
        code_version: str,
        data_digests: Mapping[str, str],
        result_scope: Mapping[str, Any] | None = None,
    ) -> None:
        self._scope_code_version = code_version
        self._scope_data_digests_json = _canonical_json(data_digests)
        self._scope_result_scope_json = _canonical_json(result_scope or {})

    def set_current_version(
        self,
        *,
        code_version: str,
        data_digests: Mapping[str, str],
        result_scope: Mapping[str, Any] | None = None,
    ) -> None:
        self.set_current_scope(
            code_version=code_version,
            data_digests=data_digests,
            result_scope=result_scope,
        )

    def store(
        self,
        eval_spec: EvalSpec,
        scored_result: ScoredResult,
        *,
        created_at: str,
    ) -> None:
        with self.write_lock():
            self.store_with_write_lock(
                eval_spec,
                scored_result,
                created_at=created_at,
            )

    def store_with_write_lock(
        self,
        eval_spec: EvalSpec,
        scored_result: ScoredResult,
        *,
        created_at: str,
    ) -> None:
        key = cache_key(eval_spec)
        if scored_result.cache_key is not None and scored_result.cache_key != key:
            raise ValueError("scored_result.cache_key does not match eval_spec")
        if scored_result.eval_spec is not None and scored_result.eval_spec != eval_spec:
            raise ValueError("scored_result.eval_spec does not match eval_spec")
        _validate_result_artifact(eval_spec, scored_result)
        _assert_cache_write_admissible(scored_result)
        objectives = _serialize_objectives(scored_result.objectives)
        serialized_margins, result_blob = _encode_result_payload(
            scored_result.feasibility_margins,
            scored_result,
        )
        corpus_version = current_corpus_version()
        def write(conn: sqlite3.Connection) -> None:
            column_limit_bytes = _result_column_limit_bytes(conn)
            data_digests_json = _checked_result_column_text(
                "data_digests",
                _canonical_json(eval_spec.data_digests),
                column_limit_bytes,
            )
            result_scope_json_value = _checked_result_column_text(
                "result_scope",
                result_scope_json(eval_spec),
                column_limit_bytes,
            )
            objective_json = _json_dump_column(
                "objectives",
                objectives,
                column_limit_bytes,
            )
            feasibility_margins_json = _json_dump_column(
                "feasibility_margins",
                serialized_margins,
                column_limit_bytes,
            )
            failing_gates_json = _json_dump_column(
                "failing_gates",
                list(scored_result.failing_gates),
                column_limit_bytes,
            )
            result_blob_json = _json_dump_column(
                "result_blob",
                result_blob,
                column_limit_bytes,
            )
            run_reference_json = _json_dump_column(
                "run_reference",
                _serialize_run_reference(scored_result.run_reference),
                column_limit_bytes,
            )
            eval_spec_json = _json_dump_column(
                "eval_spec",
                _serialize_eval_spec(eval_spec),
                column_limit_bytes,
            )
            notes_json = _json_dump_column(
                "notes",
                list(scored_result.notes),
                column_limit_bytes,
            )
            law_disclosures_json = _json_dump_column(
                "law_disclosures",
                [dict(item) for item in scored_result.law_disclosures],
                column_limit_bytes,
            )
            conn.execute(
                """
                INSERT INTO results (
                    cache_key, feedstock_id, recipe_id, profile_id, fidelity,
                    code_version, corpus_version, data_digests, result_scope,
                    feasible, failure_category, objectives, feasibility_margins,
                    failing_gates, candidate_id,
                    result_blob, run_reference, eval_spec, notes,
                    law_disclosures, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    feedstock_id = excluded.feedstock_id,
                    recipe_id = excluded.recipe_id,
                    profile_id = excluded.profile_id,
                    fidelity = excluded.fidelity,
                    code_version = excluded.code_version,
                    corpus_version = excluded.corpus_version,
                    data_digests = excluded.data_digests,
                    result_scope = excluded.result_scope,
                    feasible = excluded.feasible,
                    failure_category = excluded.failure_category,
                    objectives = excluded.objectives,
                    feasibility_margins = excluded.feasibility_margins,
                    failing_gates = excluded.failing_gates,
                    candidate_id = excluded.candidate_id,
                    result_blob = excluded.result_blob,
                    run_reference = excluded.run_reference,
                    eval_spec = excluded.eval_spec,
                    notes = excluded.notes,
                    law_disclosures = excluded.law_disclosures,
                    created_at = excluded.created_at
                """,
                (
                    key,
                    eval_spec.feedstock_id,
                    eval_spec.recipe_id,
                    eval_spec.profile_id,
                    eval_spec.fidelity,
                    eval_spec.code_version,
                    corpus_version,
                    data_digests_json,
                    result_scope_json_value,
                    int(scored_result.feasible),
                    (
                        scored_result.failure_category.value
                        if scored_result.failure_category is not None
                        else None
                    ),
                    objective_json,
                    feasibility_margins_json,
                    failing_gates_json,
                    scored_result.candidate_id,
                    result_blob_json,
                    run_reference_json,
                    eval_spec_json,
                    notes_json,
                    law_disclosures_json,
                    created_at,
                ),
            )
            conn.execute(
                "DELETE FROM objective_values WHERE cache_key = ?",
                (key,),
            )
            conn.executemany(
                """
                INSERT INTO objective_values (
                    cache_key, metric, sense, value, value_status, units, ordinal
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        key,
                        objective["metric"],
                        objective["sense"],
                        objective["value"],
                        objective["value_status"],
                        objective["units"],
                        objective["ordinal"],
                    )
                    for objective in objectives
                ],
            )

        self._execute_write(write, lock_already_held=True)

    def lookup(self, eval_spec: EvalSpec) -> ScoredResult | None:
        key = cache_key(eval_spec)
        return self.fetch(key)

    def fetch(self, cache_key_value: str) -> ScoredResult | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM results WHERE cache_key = ?",
                (cache_key_value,),
            ).fetchone()
        if row is None:
            return None
        if row["corpus_version"] != current_corpus_version():
            return None
        # Unknown disclosure is a miss. The caller re-evaluates. Do not rank
        # the stored metrics as if no flagged law ran.
        if _law_disclosures_from_row(row) is None:
            return None
        return _row_to_scored_result(row)

    def query(
        self,
        feedstock_id: str,
        *,
        profile_id: str | None = None,
        fidelity: str | None = None,
        code_version: str | None = None,
        data_digests: Mapping[str, str] | None = None,
        result_scope: Mapping[str, Any] | None = None,
    ) -> list[ScoredResult]:
        where, params = self._selector_where(
            feedstock_id,
            profile_id=profile_id,
            fidelity=fidelity,
            code_version=code_version,
            data_digests=data_digests,
            result_scope=result_scope,
        )
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM results
                WHERE {where} AND corpus_version = ?
                ORDER BY created_at DESC, cache_key ASC
                """,
                (*params, current_corpus_version()),
            ).fetchall()
        loaded: list[ScoredResult] = []
        for row in rows:
            if _law_disclosures_from_row(row) is None:
                continue
            loaded.append(_row_to_scored_result(row))
        return loaded

    def best(
        self,
        feedstock_id: str,
        *,
        objective_metric: str | None = None,
        profile_id: str | None = None,
        fidelity: str | None = None,
        code_version: str | None = None,
        data_digests: Mapping[str, str] | None = None,
        result_scope: Mapping[str, Any] | None = None,
    ) -> ScoredResult | None:
        metric = objective_metric or self._default_objective_metric(
            feedstock_id,
            profile_id=profile_id,
            fidelity=fidelity,
            code_version=code_version,
            data_digests=data_digests,
            result_scope=result_scope,
        )
        if metric is None:
            return None
        metric = canonical_objective_metric(metric)
        metric_aliases = objective_metric_aliases(metric)
        metric_placeholders = ", ".join("?" for _ in metric_aliases)
        where, params = self._selector_where(
            feedstock_id,
            profile_id=profile_id,
            fidelity=fidelity,
            code_version=code_version,
            data_digests=data_digests,
            result_scope=result_scope,
        )
        with self._connect() as conn:
            objective = conn.execute(
                f"""
                SELECT ov.sense
                FROM results r
                JOIN objective_values ov ON ov.cache_key = r.cache_key
                WHERE {where} AND r.feasible = 1 AND r.corpus_version = ?
                    AND ov.metric IN ({metric_placeholders}) AND ov.value IS NOT NULL
                GROUP BY ov.sense
                ORDER BY ov.sense ASC
                LIMIT 2
                """,
                (*params, current_corpus_version(), *metric_aliases),
            ).fetchall()
            if not objective:
                return None
            if len(objective) != 1:
                raise ValueError(f"objective {metric!r} has conflicting senses")
            sense = normalize_objective_sense(str(objective[0]["sense"]))
            value_order = "ASC" if sense == "minimize" else "DESC"
            rows = conn.execute(
                f"""
                SELECT r.*
                FROM results r
                JOIN objective_values ov ON ov.cache_key = r.cache_key
                WHERE {where} AND r.feasible = 1 AND r.corpus_version = ?
                    AND ov.metric IN ({metric_placeholders}) AND ov.value IS NOT NULL
                ORDER BY ov.value {value_order}, r.cache_key ASC
                """,
                (*params, current_corpus_version(), *metric_aliases),
            ).fetchall()
        for row in rows:
            if _law_disclosures_from_row(row) is None:
                continue
            scored = _row_to_scored_result(row)
            if scored.feasible:
                return scored
        return None

    def _default_objective_metric(
        self,
        feedstock_id: str,
        *,
        profile_id: str | None,
        fidelity: str | None,
        code_version: str | None,
        data_digests: Mapping[str, str] | None,
        result_scope: Mapping[str, Any] | None,
    ) -> str | None:
        where, params = self._selector_where(
            feedstock_id,
            profile_id=profile_id,
            fidelity=fidelity,
            code_version=code_version,
            data_digests=data_digests,
            result_scope=result_scope,
        )
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT ov.metric
                FROM results r
                JOIN objective_values ov ON ov.cache_key = r.cache_key
                WHERE {where} AND r.feasible = 1 AND r.corpus_version = ?
                    AND ov.value IS NOT NULL
                ORDER BY ov.ordinal ASC, ov.metric ASC, r.cache_key ASC
                LIMIT 1
                """,
                (*params, current_corpus_version()),
            ).fetchone()
        return canonical_objective_metric(str(row["metric"])) if row is not None else None

    def _selector_where(
        self,
        feedstock_id: str,
        *,
        profile_id: str | None,
        fidelity: str | None,
        code_version: str | None,
        data_digests: Mapping[str, str] | None,
        result_scope: Mapping[str, Any] | None,
    ) -> tuple[str, tuple[Any, ...]]:
        active_code_version = code_version or self._scope_code_version
        active_data_digests = (
            _canonical_json(data_digests)
            if data_digests is not None
            else self._scope_data_digests_json
        )
        active_result_scope = (
            _canonical_json(result_scope)
            if result_scope is not None
            else self._scope_result_scope_json
        )
        return selector_where(
            feedstock_id,
            profile_id=profile_id,
            fidelity=fidelity,
            code_version=active_code_version,
            data_digests_json=active_data_digests,
            result_scope_json=active_result_scope,
        )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path,
            timeout=self.busy_timeout_ms / 1000,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        return conn

    def _initialize(self, conn: sqlite3.Connection) -> None:
        self._create_schema(conn)
        row = conn.execute(
            "SELECT value FROM store_meta WHERE key = 'schema_version'"
        ).fetchone()
        version = int(row["value"]) if row is not None else 0
        if version > SCHEMA_VERSION:
            raise ResultStoreSchemaError(
                f"result store schema {version} is newer than supported {SCHEMA_VERSION}"
            )
        self._migrate(conn, version)

    def _create_schema(self, conn: sqlite3.Connection) -> None:
        statements = (
            """
            CREATE TABLE IF NOT EXISTS store_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS results (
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
                law_disclosures TEXT,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS objective_values (
                cache_key TEXT NOT NULL,
                metric TEXT NOT NULL,
                sense TEXT NOT NULL CHECK (sense IN ('minimize', 'maximize')),
                value REAL,
                value_status TEXT NOT NULL DEFAULT 'available',
                units TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                PRIMARY KEY (cache_key, metric),
                FOREIGN KEY (cache_key) REFERENCES results(cache_key)
                    ON DELETE CASCADE
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_results_selector
                ON results(feedstock_id, recipe_id, fidelity)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_objective_values_metric
                ON objective_values(metric, sense, ordinal, value, cache_key)
            """,
        )
        for statement in statements:
            conn.execute(statement)

    def _migrate(self, conn: sqlite3.Connection, version: int) -> None:
        if version < 1:
            conn.execute(
                """
                INSERT INTO store_meta(key, value)
                VALUES ('schema_version', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(SCHEMA_VERSION),),
            )
            version = 1
        if version < 2:
            if not _column_exists(conn, "objective_values", "ordinal"):
                conn.execute(
                    "ALTER TABLE objective_values ADD COLUMN ordinal INTEGER NOT NULL DEFAULT 0"
                )
            _migrate_objective_values_v2(conn)
            conn.execute(
                """
                INSERT INTO store_meta(key, value)
                VALUES ('schema_version', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(SCHEMA_VERSION),),
            )
            version = 2
        if version < 3:
            if not _column_exists(conn, "results", "result_scope"):
                conn.execute(
                    "ALTER TABLE results ADD COLUMN result_scope TEXT NOT NULL DEFAULT '{}'"
                )
            conn.execute(
                """
                INSERT INTO store_meta(key, value)
                VALUES ('schema_version', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(SCHEMA_VERSION),),
            )
            version = 3
        if version < 4:
            if not _column_exists(conn, "results", "corpus_version"):
                conn.execute("ALTER TABLE results ADD COLUMN corpus_version TEXT")
            conn.execute(
                """
                INSERT INTO store_meta(key, value)
                VALUES ('schema_version', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(SCHEMA_VERSION),),
            )
            version = 4
        if version < 5:
            _migrate_objective_values_v5(conn)
            conn.execute(
                """
                INSERT INTO store_meta(key, value)
                VALUES ('schema_version', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(SCHEMA_VERSION),),
            )
            version = 5
        if version < 6:
            # Nullable, with no default. Rows written before this column
            # stay NULL. NULL is an unknown disclosure, not a measured [].
            if not _column_exists(conn, "results", "law_disclosures"):
                conn.execute(
                    "ALTER TABLE results ADD COLUMN law_disclosures TEXT"
                )
            conn.execute(
                """
                INSERT INTO store_meta(key, value)
                VALUES ('schema_version', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(SCHEMA_VERSION),),
            )
            version = 6
        if version != SCHEMA_VERSION:
            raise ResultStoreSchemaError(f"unsupported result store schema {version}")
        self._refresh_current_selector_index(conn)

    def _refresh_current_selector_index(self, conn: sqlite3.Connection) -> None:
        conn.execute("DROP INDEX IF EXISTS idx_results_current_selector")
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_results_current_selector
                ON results(feedstock_id, profile_id, fidelity, result_scope, corpus_version)
            """
        )

    def _execute_write(self, operation: Any, *, lock_already_held: bool = False) -> Any:
        if lock_already_held:
            return self._execute_write_locked(operation)
        with self.write_lock():
            return self._execute_write_locked(operation)

    def _execute_write_locked(self, operation: Any) -> Any:
        last_error: sqlite3.OperationalError | None = None
        for attempt in range(WRITE_RETRY_ATTEMPTS):
            conn: sqlite3.Connection | None = None
            try:
                conn = self._connect()
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("BEGIN IMMEDIATE")
                result = operation(conn)
                conn.commit()
                return result
            except sqlite3.OperationalError as exc:
                if conn is not None:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                if not _is_locked_error(exc) or attempt == WRITE_RETRY_ATTEMPTS - 1:
                    raise
                last_error = exc
                time.sleep(WRITE_RETRY_BASE_DELAY_S * (2**attempt))
            finally:
                if conn is not None:
                    conn.close()
        raise last_error if last_error is not None else RuntimeError("write retry failed")


def _law_disclosures_from_row(row: sqlite3.Row) -> tuple[dict[str, Any], ...] | None:
    """Measured disclosures, or None when the column is absent or NULL."""

    from simulator.vapour_rail.run_disclosure import parse_stored_disclosure_field

    keys = row.keys() if hasattr(row, "keys") else ()
    if "law_disclosures" not in keys:
        return None
    return parse_stored_disclosure_field(row["law_disclosures"], present=True)


def _row_to_scored_result(row: sqlite3.Row) -> ScoredResult:
    failure_category = row["failure_category"]
    failure = FailureCategory(failure_category) if failure_category is not None else None
    margins, result_blob = _decode_result_payload(
        row["feasibility_margins"],
        row["result_blob"],
    )
    feasible = grounded_result_feasible(
        bool(row["feasible"]),
        failure_category=failure,
        margins=margins,
    )
    objectives = _deserialize_objectives(_json_load(row["objectives"]))
    result = ScoredResult(
        candidate_id=row["candidate_id"],
        eval_spec=_deserialize_eval_spec(_json_load(row["eval_spec"])),
        cache_key=row["cache_key"],
        feasible=feasible,
        failure_category=failure,
        # Preserve measured objectives on infeasible rows so cache replay tells
        # the optimizer the same finite values as the live evaluation.
        objectives=objectives,
        feasibility_margins=margins,
        failing_gates=grounded_failing_gates(
            tuple(_json_load(row["failing_gates"])),
            margins=margins,
        ),
        run_reference=_deserialize_run_reference(
            _json_load(row["run_reference"]),
            result_blob,
        ),
        notes=tuple(_json_load(row["notes"])),
        law_disclosures=_law_disclosures_from_row(row),
    )
    from simulator.vapour_rail.run_disclosure import accept_stored_memo

    # The row is the cache entry. This is the only read that re-registers it.
    accept_stored_memo({"law_disclosures": row["law_disclosures"]})
    reasons = _read_compatibility_rejections(result)
    if not reasons:
        return result
    note = READ_COMPATIBILITY_REJECTION_NOTE_PREFIX + "|".join(reasons)
    if note in result.notes:
        return result
    return replace(result, notes=(*result.notes, note))


def _read_compatibility_rejections(scored_result: ScoredResult) -> tuple[str, ...]:
    try:
        return _cache_write_rejections(scored_result)
    except (TypeError, ValueError) as exc:
        return (f"admission_check_error:{type(exc).__name__}:{exc}",)


def _validate_result_artifact(eval_spec: EvalSpec, scored_result: ScoredResult) -> None:
    if scored_result.cache_key is None:
        raise ValueError("result artifact missing cache_key")
    if scored_result.cache_key != cache_key(eval_spec):
        raise ValueError("scored_result.cache_key does not match eval_spec")
    if scored_result.feasible:
        if scored_result.objectives is None:
            raise ValueError("result artifact missing objectives")
    elif scored_result.failure_category is None:
        raise ValueError("result artifact missing failure_category")
    if not scored_result.feasibility_margins:
        raise ValueError("result artifact missing feasibility_margins")
    if not _artifact_backend_statuses(scored_result):
        raise ValueError("result artifact missing backend_status")


def grounded_result_feasible(
    stored_feasible: bool,
    *,
    failure_category: FailureCategory | str | None,
    margins: Mapping[str, GateMargin],
) -> bool:
    """Re-derive feasible from grounded margins, failing closed for legacy gaps.

    SC-42 intentionally drops legacy/corrupt rows with stored feasible=1 but
    missing, empty, or malformed feasibility_margins from feasible surfaces.
    Stored-infeasible rows without re-derivable margins remain infeasible.
    """

    if failure_category not in (None, ""):
        return False
    if margins:
        return all(bool(margin.feasible) for margin in margins.values())
    return False


def grounded_failing_gates(
    stored_failing_gates: Sequence[str],
    *,
    margins: Mapping[str, GateMargin],
) -> tuple[str, ...]:
    if margins:
        return tuple(
            str(gate)
            for gate, margin in margins.items()
            if not bool(margin.feasible)
        )
    return tuple(str(gate) for gate in stored_failing_gates)


def reground_scored_result(scored_result: ScoredResult) -> ScoredResult:
    feasible = grounded_result_feasible(
        scored_result.feasible,
        failure_category=scored_result.failure_category,
        margins=scored_result.feasibility_margins,
    )
    failing_gates = grounded_failing_gates(
        scored_result.failing_gates,
        margins=scored_result.feasibility_margins,
    )
    if feasible == scored_result.feasible and failing_gates == scored_result.failing_gates:
        return scored_result
    return ScoredResult(
        candidate_id=scored_result.candidate_id,
        eval_spec=scored_result.eval_spec,
        cache_key=scored_result.cache_key,
        feasible=feasible,
        failure_category=None if feasible else scored_result.failure_category,
        # Re-grounding feasibility must not erase finite measured objectives.
        objectives=scored_result.objectives,
        feasibility_margins=scored_result.feasibility_margins,
        failing_gates=failing_gates,
        run_reference=scored_result.run_reference,
        notes=scored_result.notes,
        law_disclosures=scored_result.law_disclosures,
    )


def _assert_cache_write_admissible(scored_result: ScoredResult) -> None:
    reasons = _cache_write_rejections(scored_result)
    if reasons:
        raise ResultStoreWriteRejected(reasons)


def _cache_write_rejections(scored_result: ScoredResult) -> tuple[str, ...]:
    if not scored_result.feasible:
        return ()
    trust = collect_result_trust_carriers(scored_result)
    reasons: list[str] = []
    backend_status = _agreed_carrier_value(trust.backend_statuses)
    backend_authoritative = _agreed_carrier_value(trust.backend_authorities)
    allow_internal_analytical_cache = (
        _agreed_carrier_value(trust.evidence_classes)
        == ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
        and backend_authoritative is False
        and not any(trust.certification_allowances)
    )
    if backend_authoritative is not True:
        reasons.append("non_authoritative_backend")
    contradiction = _backend_status_admission_rejection(
        backend_status,
        backend_authoritative,
    )
    if contradiction is not None:
        reasons.append(contradiction)
    reasons.extend(_artifact_authority_rejections(scored_result, trust=trust))
    approximate_cache = _approximate_reduced_real_cache_state(scored_result)
    if approximate_cache is not None:
        reasons.append(f"approximate_reduced_real_cache_state:{approximate_cache}")
    closure_rejection = _mass_balance_closure_rejection(scored_result)
    if closure_rejection is not None:
        reasons.append(closure_rejection)
    if _has_out_of_domain_provenance(scored_result):
        reasons.append("out_of_domain_provenance")
    if allow_internal_analytical_cache:
        # Keep analytical results reusable within their own evidence class;
        # authority and certification remain false, and all other admission
        # rejections continue to apply.
        reasons = [
            reason
            for reason in reasons
            if reason
            not in {
                "non_authoritative_backend",
                "certification_forbidden",
                "backend_name_non_authoritative:internal-analytical",
            }
        ]
    return tuple(dict.fromkeys(reasons))


def _artifact_backend_statuses(scored_result: ScoredResult) -> tuple[str, ...]:
    return collect_result_trust_carriers(scored_result).backend_statuses


def _artifact_authority_rejections(
    scored_result: ScoredResult,
    *,
    trust: ResultTrustCarriers | None = None,
) -> tuple[str, ...]:
    trust = trust or collect_result_trust_carriers(scored_result)
    distinct_names = tuple(dict.fromkeys(trust.backend_names))
    distinct_evidence = tuple(dict.fromkeys(trust.evidence_classes))
    reasons = list(trust.disagreement_rejections)
    if not distinct_evidence:
        reasons.append("missing_evidence_class")
    # ★ ABSENCE CANNOT PROVE CERTIFICATION. This was
    # `any(not allowed for allowed in trust.certification_allowances)`, which
    # fires when a carrier HONESTLY declares False and passes VACUOUSLY when the
    # field is omitted -- `any(())` is False. Every axis in
    # collect_result_trust_carriers appends only when the value is not None, so
    # an omitted field yields an EMPTY tuple, and the field itself defaults to
    # None on RunReference. The detector therefore detected honesty, not
    # dishonesty: it selected against the producers that fill the field in.
    #
    # The sibling axes already read absence correctly -- an empty backend_names
    # becomes backend_name_non_authoritative:missing, an empty evidence_classes
    # becomes missing_evidence_class, and the authority axis above uses exactly
    # the idiom used here. This converges the odd one out rather than adding a
    # rule; it also makes DISAGREEING carriers deny, which they should, since
    # carriers that do not agree have not established certification either.
    #
    # ★★ FEASIBILITY IN THIS CACHE IS NOT A TRUST SIGNAL. certification_allowed
    # is the class-and-status verdict from the fidelity vocabulary. For a
    # certifying real-engine class (melts, magemin) that verdict is not enough:
    # the row must also carry the engine_version the adapter wrote on the same
    # mapping as the backend name it wrote. A consistent alphamelts/melts/ok
    # claim with no such stamp is refused. The stamp is not a signature. An
    # omitted certification field stays certification_forbidden and does not
    # reach the stamp check. Do not read a cached feasible row as signed.
    certification_allowed = _agreed_carrier_value(trust.certification_allowances)
    if certification_allowed is not True:
        reasons.append("certification_forbidden")
    else:
        agreed_evidence = _agreed_carrier_value(trust.evidence_classes)
        agreed_backend = _agreed_carrier_value(trust.backend_names)
        reasons.extend(
            real_engine_producer_stamp_rejections(
                trust,
                evidence_class=(
                    agreed_evidence if isinstance(agreed_evidence, str) else None
                ),
                claimed_backend=(
                    agreed_backend if isinstance(agreed_backend, str) else None
                ),
            )
        )
    requires_inherited_evidence_class = any(trust.inherited_evidence_requirements)
    evidence_candidates: tuple[str | None, ...] = (
        distinct_evidence if distinct_evidence else (None,)
    )
    for name in distinct_names or (None,):
        for evidence_class in evidence_candidates:
            rejection = _backend_evidence_admission_rejection(
                name,
                evidence_class,
                requires_inherited_evidence_class=requires_inherited_evidence_class,
            )
            if rejection is not None:
                reasons.append(rejection)
    return tuple(dict.fromkeys(reasons))


def _backend_name_admission_rejection(backend_name: str | None) -> str | None:
    return _backend_evidence_admission_rejection(backend_name, None)


def _backend_evidence_admission_rejection(
    backend_name: str | None,
    evidence_class: str | None,
    *,
    requires_inherited_evidence_class: bool = False,
) -> str | None:
    rejection = backend_evidence_authority_rejection(
        backend_name,
        evidence_class,
        requires_inherited_evidence_class=requires_inherited_evidence_class,
    )
    if rejection == "backend_name_non_authoritative":
        name = "missing" if backend_name is None else backend_name
        return f"backend_name_non_authoritative:{name}"
    if rejection == "inherited_evidence_class_required":
        if requires_inherited_evidence_class:
            return "inherited_evidence_class_required"
        return "backend_name_requires_inherited_evidence_class:cached-real"
    if rejection == "evidence_class_non_authoritative":
        return f"evidence_class_non_authoritative:{evidence_class}"
    return None


def _agreed_carrier_value(values: Sequence[Any]) -> Any | None:
    distinct = tuple(dict.fromkeys(values))
    return distinct[0] if len(distinct) == 1 else None


def _backend_status_admission_rejection(
    backend_status: str | None,
    backend_authoritative: bool | None,
) -> str | None:
    """Reject cache admissions whose feasibility contradicts their run status.

    The primary predicate is feasible-vs-degrading: an authoritative backend
    may refuse work, but a refusal cannot produce a feasible cached result.
    The legacy diagnostic-stub token is outside that status partition and is
    separately forbidden from claiming backend authority.
    """
    status = str(backend_status or "").strip()
    if status.lower() in DEGRADING_INTENT_RESULT_STATUSES:
        return f"feasible_result_carries_degrading_backend_status:{status}"
    if (
        backend_authoritative is True
        and status.lower() == LEGACY_ANALYTICAL_BACKEND_DIAGNOSTIC_TOKEN
    ):
        return f"backend_authority_contradicts_status:{status}"
    return None


def _approximate_reduced_real_cache_state(scored_result: ScoredResult) -> str | None:
    for carrier in _admission_carriers(scored_result):
        for state in _cache_states_from_carrier(carrier):
            normalized = str(state).strip()
            if normalized in APPROXIMATE_REDUCED_REAL_CACHE_STATES:
                return normalized
    return None


def _cache_states_from_carrier(carrier: Any) -> tuple[Any, ...]:
    states: list[Any] = []
    for key in ("cache_state", "reduced_real_cache_state"):
        state = _carrier_value(carrier, key)
        if state is not None:
            states.append(state)
    for key in ("per_hour", "per_hour_summary"):
        per_hour = _carrier_value(carrier, key)
        if not isinstance(per_hour, SequenceABC) or isinstance(per_hour, (str, bytes)):
            continue
        for entry in per_hour:
            if entry is None:
                continue
            state = _carrier_value(entry, "reduced_real_cache_state")
            if state is not None:
                states.append(state)
    return tuple(states)


def _carrier_value(carrier: Any, key: str) -> Any:
    if carrier is None:
        return None
    if isinstance(carrier, Mapping):
        return carrier.get(key)
    return getattr(carrier, key, None)


def _has_carrier_key(carrier: Any, key: str) -> bool:
    if carrier is None:
        return False
    if isinstance(carrier, Mapping):
        return key in carrier
    return hasattr(carrier, key)


def _mass_balance_closure_rejection(scored_result: ScoredResult) -> str | None:
    payloads = _iter_mass_balance_payloads(scored_result)
    if not payloads:
        return "no_mass_balance_proof"
    for payload in payloads:
        rejection = _mass_balance_payload_rejection(payload)
        if rejection is not None:
            return rejection
    return None


def _iter_mass_balance_payloads(scored_result: ScoredResult) -> tuple[Any, ...]:
    payloads: list[Any] = []
    for carrier in _admission_carriers(scored_result):
        payloads.extend(_mass_balance_payloads_from_carrier(carrier))
    return tuple(payloads)


def _mass_balance_payloads_from_carrier(carrier: Any) -> tuple[Any, ...]:
    payloads: list[Any] = []
    if _has_carrier_key(carrier, "mass_balance_error_pct") or _has_carrier_key(
        carrier, "mass_balance_error_category"
    ):
        payloads.append(carrier)

    mass_closure = _carrier_value(carrier, "mass_closure")
    if mass_closure is not None:
        payloads.append(mass_closure)
    product_yield_table = _carrier_value(carrier, "product_yield_table")
    if product_yield_table is not None:
        nested = _carrier_value(product_yield_table, "mass_closure")
        if nested is not None:
            payloads.append(nested)

    payloads.extend(_mass_balance_snapshot_payloads(_carrier_value(carrier, "snapshots")))
    record = _carrier_value(carrier, "record")
    if record is not None:
        payloads.extend(
            _mass_balance_snapshot_payloads(_carrier_value(record, "snapshots"))
        )
    return tuple(payloads)


def _mass_balance_snapshot_payloads(snapshots: Any) -> tuple[Any, ...]:
    if not isinstance(snapshots, SequenceABC) or isinstance(snapshots, (str, bytes)):
        return ()
    return tuple(snapshots)


def _mass_balance_payload_rejection(payload: Any) -> str | None:
    category = str(_carrier_value(payload, "mass_balance_error_category") or "")
    if category:
        return f"mass_balance_closure_breach:{category}"
    status = str(_carrier_value(payload, "status") or "")
    if status and status != "closed":
        if status == "open":
            return "mass_balance_closure_breach:open"
        return f"mass_balance_closure_not_closed:{status}"
    raw = _first_present(
        payload,
        (
            "mass_balance_error_pct",
            "balance_error_pct",
            "closure_pct",
        ),
    )
    if raw is None:
        return None
    try:
        closure_pct = float(raw)
    except (TypeError, ValueError):
        return "mass_balance_closure_nonfinite"
    if not math.isfinite(closure_pct):
        return "mass_balance_closure_nonfinite"
    if abs(closure_pct) > MASS_BALANCE_ABORT_PCT:
        return (
            "mass_balance_closure_breach:"
            f"{closure_pct:.12g}%>{MASS_BALANCE_ABORT_PCT:.12g}%"
        )
    return None


def _first_present(carrier: Any, keys: Sequence[str]) -> Any:
    for key in keys:
        if _has_carrier_key(carrier, key):
            return _carrier_value(carrier, key)
    return None


def _has_out_of_domain_provenance(scored_result: ScoredResult) -> bool:
    if scored_result.failure_category is FailureCategory.OUT_OF_DOMAIN:
        return True
    for carrier in _admission_carriers(scored_result):
        if _extract_backend_status(carrier) == "out_of_domain":
            return True
        if _extract_backend_status_reason(carrier) is not None:
            return True
        if _contains_out_of_domain_marker(carrier):
            return True
    return False


def _extract_backend_status_reason(carrier: Any) -> str | None:
    if carrier is None:
        return None
    raw = _carrier_value(carrier, "backend_status_reason")
    if raw is not None:
        return str(raw)
    for key in ("per_hour", "hours"):
        nested = _carrier_value(carrier, key)
        if isinstance(nested, SequenceABC) and not isinstance(nested, (str, bytes)):
            for item in reversed(tuple(nested)):
                reason = _extract_backend_status_reason(item)
                if reason is not None:
                    return reason
    for key in ("trace", "backend_diagnostics", "diagnostics"):
        reason = _extract_backend_status_reason(_carrier_value(carrier, key))
        if reason is not None:
            return reason
    return None


def _contains_out_of_domain_marker(
    carrier: Any,
    *,
    depth: int = 0,
    seen: set[int] | None = None,
) -> bool:
    if carrier is None or depth > 6:
        return False
    if seen is None:
        seen = set()
    marker = id(carrier)
    if marker in seen:
        return False
    seen.add(marker)
    if isinstance(carrier, Mapping):
        if carrier.get("out_of_domain_crash_point") is not None:
            return True
        if carrier.get("backend_status_reason") not in (None, ""):
            return True
        values = carrier.values()
    elif isinstance(carrier, SequenceABC) and not isinstance(carrier, (str, bytes)):
        values = carrier
    else:
        values = (
            getattr(carrier, attr)
            for attr in (
                "trace",
                "backend_diagnostics",
                "diagnostics",
                "out_of_domain_crash_point",
                "backend_status_reason",
            )
            if hasattr(carrier, attr)
        )
    return any(
        _contains_out_of_domain_marker(value, depth=depth + 1, seen=seen)
        for value in values
    )


def _serialize_eval_spec(eval_spec: EvalSpec) -> dict[str, Any]:
    payload = {
        field.name: _jsonable(getattr(eval_spec, field.name))
        for field in fields(type(eval_spec))
    }
    if not eval_spec.allow_fallback_vapor:
        payload.pop("vapor_pressure_fallback_provider_id", None)
    if not eval_spec.stop_at_stage0_exit:
        payload.pop("stop_at_stage0_exit", None)
    return payload


def _deserialize_eval_spec(payload: Mapping[str, Any]) -> EvalSpec:
    eval_spec_type = payload.get("eval_spec_type")
    if eval_spec_type == "prefix":
        return PrefixEvalSpec(**_eval_spec_kwargs(PrefixEvalSpec, payload))
    if eval_spec_type is not None:
        raise ResultStoreSchemaError(f"unknown eval_spec_type {eval_spec_type!r}")
    return EvalSpec(**_eval_spec_kwargs(EvalSpec, payload))


def _eval_spec_kwargs(eval_spec_cls: type[EvalSpec], payload: Mapping[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for field in fields(eval_spec_cls):
        if field.name in payload:
            values[field.name] = payload[field.name]
        elif field.default is not MISSING:
            values[field.name] = field.default
        elif field.default_factory is not MISSING:
            values[field.name] = field.default_factory()
        else:
            raise KeyError(field.name)
    return values


def _serialize_objectives(objectives: ObjectiveVector | None) -> list[dict[str, Any]]:
    if objectives is None:
        return []
    evidence_by_metric = objectives.evidence if isinstance(objectives.evidence, Mapping) else {}
    rows: list[dict[str, Any]] = []
    for value in objectives.values:
        evidence_item = (
            evidence_by_metric.get(value.metric)
            if isinstance(evidence_by_metric, Mapping)
            else None
        )
        payload = {
            "metric": value.metric,
            "sense": value.sense,
            "value": value.value,
            "value_status": _objective_value_status(value.value, evidence_item),
            "units": value.units,
            "ordinal": value.ordinal,
        }
        if value.metric in evidence_by_metric:
            payload["evidence_schema_version"] = OBJECTIVE_EVIDENCE_SCHEMA_VERSION
            evidence_item = evidence_by_metric[value.metric]
            payload["evidence"] = _jsonable(evidence_item)
        rows.append(payload)
    return rows


def _deserialize_objectives(payload: Sequence[Mapping[str, Any]]) -> ObjectiveVector | None:
    if not payload:
        return None
    values: list[ObjectiveValue] = []
    evidence: dict[str, Any] = {}
    for ordinal, item in enumerate(payload):
        metric = str(item["metric"])
        values.append(
            ObjectiveValue(
                metric=metric,
                sense=_objective_payload_sense(item),
                value=(
                    None
                    if item.get("value") is None
                    else float(item["value"])
                ),
                units=str(item.get("units", "")),
                ordinal=int(item.get("ordinal", ordinal)),
            )
        )
        evidence_payload = _objective_evidence_payload(metric, item)
        if evidence_payload is not None:
            evidence[metric] = evidence_payload
    return ObjectiveVector(tuple(values), evidence=evidence)


def _objective_evidence_payload(metric: str, item: Mapping[str, Any]) -> Any | None:
    if "evidence" not in item:
        return None
    version = item.get("evidence_schema_version")
    if version == OBJECTIVE_EVIDENCE_SCHEMA_VERSION and not isinstance(version, bool):
        return _jsonable(item["evidence"])
    warnings.warn(
        (
            f"objective evidence for {metric!r} has unsupported "
            f"evidence_schema_version {version!r}; treating evidence as absent"
        ),
        RuntimeWarning,
        stacklevel=2,
    )
    return None


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row["name"] == column for row in conn.execute(f"PRAGMA table_info({table})"))


def _column_notnull(conn: sqlite3.Connection, table: str, column: str) -> bool:
    for row in conn.execute(f"PRAGMA table_info({table})"):
        if row["name"] == column:
            return bool(row["notnull"])
    return False


def _migrate_objective_values_v2(conn: sqlite3.Connection) -> None:
    rows = conn.execute("SELECT cache_key, objectives FROM results").fetchall()
    for row in rows:
        payload = _json_load(row["objectives"])
        if not payload:
            continue
        updated_payload: list[dict[str, Any]] = []
        for ordinal, item in enumerate(payload):
            updated = dict(item)
            updated["sense"] = _objective_payload_sense(updated)
            updated["ordinal"] = int(updated.get("ordinal", ordinal))
            updated_payload.append(updated)
            conn.execute(
                """
                UPDATE objective_values
                SET sense = ?, ordinal = ?
                WHERE cache_key = ? AND metric = ?
                """,
                (
                    updated["sense"],
                    updated["ordinal"],
                    row["cache_key"],
                    str(updated["metric"]),
                ),
            )
        conn.execute(
            "UPDATE results SET objectives = ? WHERE cache_key = ?",
            (_json_dump(updated_payload), row["cache_key"]),
        )


def _migrate_objective_values_v5(conn: sqlite3.Connection) -> None:
    has_value_status = _column_exists(conn, "objective_values", "value_status")
    value_is_not_null = _column_notnull(conn, "objective_values", "value")
    if has_value_status and not value_is_not_null:
        conn.execute(
            """
            UPDATE objective_values
            SET value_status = CASE
                WHEN value_status IS NULL OR value_status = '' THEN
                    CASE WHEN value IS NULL THEN 'unavailable' ELSE 'available' END
                ELSE value_status
            END
            """
        )
        return

    conn.execute("DROP INDEX IF EXISTS idx_objective_values_metric")
    conn.execute("ALTER TABLE objective_values RENAME TO objective_values_legacy_v5")
    conn.execute(
        """
        CREATE TABLE objective_values (
            cache_key TEXT NOT NULL,
            metric TEXT NOT NULL,
            sense TEXT NOT NULL CHECK (sense IN ('minimize', 'maximize')),
            value REAL,
            value_status TEXT NOT NULL DEFAULT 'available',
            units TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            PRIMARY KEY (cache_key, metric),
            FOREIGN KEY (cache_key) REFERENCES results(cache_key)
                ON DELETE CASCADE
        )
        """
    )
    status_expr = (
        """
        CASE
            WHEN value_status IS NULL OR value_status = '' THEN
                CASE WHEN value IS NULL THEN 'unavailable' ELSE 'available' END
            ELSE value_status
        END
        """
        if has_value_status
        else "CASE WHEN value IS NULL THEN 'unavailable' ELSE 'available' END"
    )
    conn.execute(
        f"""
        INSERT INTO objective_values (
            cache_key, metric, sense, value, value_status, units, ordinal
        )
        SELECT cache_key, metric, sense, value, {status_expr}, units, ordinal
        FROM objective_values_legacy_v5
        """
    )
    conn.execute("DROP TABLE objective_values_legacy_v5")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_objective_values_metric
            ON objective_values(metric, sense, ordinal, value, cache_key)
        """
    )


def _objective_value_status(value: Any, evidence: Any) -> str:
    if isinstance(evidence, Mapping):
        evidence_status = evidence.get("value_status")
        if evidence_status == "partial":
            return "partial"
    if value is not None:
        return "available"
    if isinstance(evidence, Mapping):
        for key in ("value_status", "lifespan_cost_status", "status"):
            raw = evidence.get(key)
            if raw is not None and str(raw):
                return str(raw)
    return "unavailable"


def _is_locked_error(exc: sqlite3.OperationalError) -> bool:
    return "database is locked" in str(exc).lower() or "database schema is locked" in str(exc).lower()


def _objective_payload_sense(item: Mapping[str, Any]) -> str:
    if "sense" not in item:
        raise ValueError("objective sense is required")
    return normalize_objective_sense(str(item["sense"]))


def _serialize_margins(
    margins: Mapping[str, GateMargin | Mapping[str, Any]],
    *,
    shared_status_payloads: dict[str, Any] | None = None,
    shared_status_payload_ids: dict[int, tuple[Any, str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for gate, margin in margins.items():
        if isinstance(margin, GateMargin):
            payload = {
                "gate": margin.gate,
                "feasible": margin.feasible,
                "margin": _json_number(margin.margin, f"{gate}.margin"),
                "threshold": {
                    "id": margin.threshold.id,
                    "value": margin.threshold.value,
                    "units": margin.threshold.units,
                    "source": margin.threshold.source,
                    "source_ref": margin.threshold.source_ref,
                    "tolerance": margin.threshold.tolerance,
                },
                "observed": (
                    None
                    if margin.status == "unavailable" and margin.observed is None
                    else _json_number(margin.observed, f"{gate}.observed")
                ),
                "detail": margin.detail,
            }
            _add_margin_status_fields(
                payload,
                margin,
                shared_status_payloads=shared_status_payloads,
                shared_status_payload_ids=shared_status_payload_ids,
            )
        else:
            payload = {}
            for key, value in margin.items():
                key_string = str(key)
                if key_string == "status_payload" and isinstance(value, MappingABC):
                    payload[key_string] = _serialize_status_payload(
                        value,
                        shared_status_payloads=shared_status_payloads,
                        shared_status_payload_ids=shared_status_payload_ids,
                    )
                else:
                    payload[key_string] = _jsonable(value)
        result[gate] = payload
    return result


def _add_margin_status_fields(
    payload: dict[str, Any],
    margin: GateMargin,
    *,
    shared_status_payloads: dict[str, Any] | None = None,
    shared_status_payload_ids: dict[int, tuple[Any, str, Any]] | None = None,
) -> None:
    payload["status"] = margin.status
    payload["authoritative"] = bool(margin.authoritative)
    payload["output_status"] = margin.output_status
    if margin.status_reason:
        payload["status_reason"] = margin.status_reason
    if margin.status_payload:
        payload["status_payload"] = _serialize_status_payload(
            margin.status_payload,
            shared_status_payloads=shared_status_payloads,
            shared_status_payload_ids=shared_status_payload_ids,
        )


def _serialize_status_payload(
    status_payload: Mapping[str, Any],
    *,
    shared_status_payloads: dict[str, Any] | None,
    shared_status_payload_ids: dict[int, tuple[Any, str, Any]] | None,
) -> dict[str, Any]:
    serialized: dict[str, Any] = {}
    for key, value in status_payload.items():
        key_string = str(key)
        if (
            shared_status_payloads is not None
            and key_string in _COATING_RECORD_LIST_FIELDS
            and isinstance(value, (list, tuple))
        ):
            serialized[key_string] = _serialize_coating_records(
                value,
                shared_status_payloads,
                shared_status_payload_ids,
            )
        else:
            serialized[key_string] = _jsonable(value)
    return serialized


def _serialize_coating_records(
    records: SequenceABC[Any],
    shared_status_payloads: dict[str, Any],
    shared_status_payload_ids: dict[int, tuple[Any, str, Any]] | None,
) -> list[Any]:
    serialized_records: list[Any] = []
    for record in records:
        if not isinstance(record, MappingABC):
            serialized_records.append(_jsonable(record))
            continue
        serialized_record: dict[str, Any] = {}
        for key, value in record.items():
            key_string = str(key)
            if (
                key_string in _SHARED_COATING_RECORD_FIELDS
                and isinstance(value, MappingABC)
            ):
                identity = id(value)
                cached = (
                    shared_status_payload_ids.get(identity)
                    if shared_status_payload_ids is not None
                    else None
                )
                if cached is not None and cached[0] is value:
                    _, digest, shared_value = cached
                else:
                    shared_value = _jsonable(value)
                    digest = hashlib.sha256(
                        _json_dump(shared_value).encode()
                    ).hexdigest()
                    if shared_status_payload_ids is not None:
                        shared_status_payload_ids[identity] = (
                            value,
                            digest,
                            shared_value,
                        )
                shared_status_payloads.setdefault(digest, shared_value)
                serialized_record[key_string] = {
                    _SHARED_STATUS_PAYLOAD_REF_KEY: digest,
                }
            else:
                serialized_record[key_string] = _jsonable(value)
        serialized_records.append(serialized_record)
    return serialized_records


def _deserialize_margins(
    payload: Mapping[str, Mapping[str, Any]],
    *,
    shared_status_payloads: Mapping[str, Any] | None = None,
) -> dict[str, GateMargin]:
    margins: dict[str, GateMargin] = {}
    decoded_shared_payloads: dict[str, Mapping[str, Any]] = {}
    for gate, item in payload.items():
        threshold = item["threshold"]
        gate_name = str(item["gate"])
        authoritative_raw = item.get("authoritative", False)
        status_value = str(item.get("status", "warning"))
        authoritative_value = _strict_bool(authoritative_raw)
        output_status = str(item.get("output_status", "status_bearing"))
        status_reason = str(item.get("status_reason", ""))
        status_payload = (
            _jsonable(item.get("status_payload", {}))
            if isinstance(item.get("status_payload", {}), Mapping)
            else {}
        )
        if isinstance(status_payload, dict):
            _resolve_shared_coating_records(
                status_payload,
                shared_status_payloads,
                decoded_shared_payloads,
            )
        observed_raw = item.get("observed")
        observed_value = (
            None
            if status_value == "unavailable" and observed_raw is None
            else _decode_json_number(observed_raw, f"{gate}.observed")
        )
        threshold_value = float(threshold["value"])
        threshold_tolerance = float(threshold.get("tolerance", 0.0))
        feasible_value = bool(item["feasible"])
        if gate_name == "coating":
            explicit_verdict = status_payload.get("coating_verdict")
            unavailable = (
                status_value == "unavailable"
                or output_status == "unavailable"
                or explicit_verdict == "unavailable"
            )
            if unavailable:
                feasible_value = False
                authoritative_value = False
                status_value = "unavailable"
                status_reason = status_reason or "coating wall evidence unavailable"
                status_payload = {
                    **status_payload,
                    "coating_verdict": "unavailable",
                    "coating_unavailable_reason": status_reason,
                }
            else:
                grounded_authority = (
                    None
                    if explicit_verdict in {"clear", "violated"}
                    else _coating_margin_grounded_authority(status_payload)
                )
                if grounded_authority is not None:
                    authoritative_value = bool(
                        grounded_authority.get("authoritative_for_coating", False)
                    )
                    status_value = "available" if authoritative_value else "warning"
                    output_status = str(
                        grounded_authority.get("output_status")
                        or ("authoritative" if authoritative_value else "status_bearing")
                    )
                    status_reason = (
                        ""
                        if authoritative_value
                        else str(grounded_authority.get("message", "non-authoritative coating"))
                    )
                    status_payload = _jsonable(grounded_authority)
        margins[str(gate)] = GateMargin(
            gate=gate_name,
            feasible=feasible_value,
            margin=_decode_json_number(item["margin"], f"{gate}.margin"),
            threshold=ThresholdSpec(
                id=str(threshold["id"]),
                value=threshold_value,
                units=str(threshold["units"]),
                source=threshold["source"],
                source_ref=str(threshold["source_ref"]),
                tolerance=threshold_tolerance,
            ),
            observed=observed_value,
            detail=str(item["detail"]),
            status=status_value,
            authoritative=authoritative_value,
            output_status=output_status,
            status_reason=status_reason,
            status_payload=status_payload,
        )
    return margins


def _resolve_shared_coating_records(
    status_payload: dict[str, Any],
    shared_status_payloads: Mapping[str, Any] | None,
    decoded_shared_payloads: dict[str, Mapping[str, Any]],
) -> None:
    for field in _COATING_RECORD_LIST_FIELDS:
        records = status_payload.get(field)
        if not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            for key in _SHARED_COATING_RECORD_FIELDS:
                reference = record.get(key)
                if not isinstance(reference, MappingABC) or (
                    _SHARED_STATUS_PAYLOAD_REF_KEY not in reference
                ):
                    continue
                raw_digest = reference[_SHARED_STATUS_PAYLOAD_REF_KEY]
                if (
                    set(reference) != {_SHARED_STATUS_PAYLOAD_REF_KEY}
                    or not isinstance(raw_digest, str)
                    or not raw_digest
                ):
                    raise ResultStoreSchemaError(
                        "optimizer result-store shared coating reference is malformed"
                    )
                digest = raw_digest
                if digest not in decoded_shared_payloads:
                    if shared_status_payloads is None or digest not in shared_status_payloads:
                        raise ResultStoreSchemaError(
                            "optimizer result-store shared coating payload is missing: "
                            f"{digest}"
                        )
                    raw_shared_value = shared_status_payloads[digest]
                    if not isinstance(raw_shared_value, MappingABC):
                        raise ResultStoreSchemaError(
                            "optimizer result-store shared coating payload is malformed: "
                            f"{digest}"
                        )
                    shared_value = _jsonable(raw_shared_value)
                    if not isinstance(shared_value, MappingABC):
                        raise ResultStoreSchemaError(
                            "optimizer result-store shared coating payload is malformed: "
                            f"{digest}"
                        )
                    if hashlib.sha256(_json_dump(shared_value).encode()).hexdigest() != digest:
                        raise ResultStoreSchemaError(
                            "optimizer result-store shared coating reference does not match: "
                            f"{digest}"
                        )
                    decoded_shared_payloads[digest] = shared_value
                record[key] = decoded_shared_payloads[digest]


def _deserialize_grounding_margins(
    payload: Any,
    *,
    shared_status_payloads: Mapping[str, Any] | None = None,
) -> dict[str, GateMargin]:
    try:
        decoded = _json_load(payload) if isinstance(payload, str) else payload
    except (TypeError, ValueError):
        return {}
    if not isinstance(decoded, Mapping):
        return {}
    try:
        return _deserialize_margins(
            decoded,
            shared_status_payloads=shared_status_payloads,
        )
    except (KeyError, TypeError, ValueError):
        return {}


def _coating_margin_grounded_authority(
    status_payload: Mapping[str, Any],
) -> dict[str, Any] | None:
    deposited_species = _coating_margin_deposited_species(status_payload)
    if not deposited_species:
        zero_deposit_authority = wall_deposit_sticking_authority_status(
            {},
            status_payload,
        )
        availability = wall_deposit_figure_availability(
            has_positive_deposit=False,
            authority=zero_deposit_authority,
        )
        if availability.status == "refused":
            return zero_deposit_authority
        return None
    wall_deposit = {species: 1.0 for species in deposited_species}
    return wall_deposit_sticking_authority_status(wall_deposit, status_payload)


def _coating_margin_deposited_species(
    status_payload: Mapping[str, Any],
) -> tuple[str, ...]:
    raw = status_payload.get("deposited_species")
    if isinstance(raw, str):
        return (raw,) if raw else ()
    if not isinstance(raw, SequenceABC):
        return ()
    return tuple(sorted(str(species) for species in raw if str(species)))


def _serialize_run_reference(run_reference: RunReference | None) -> dict[str, Any] | None:
    if run_reference is None:
        return None
    return {
        "status": run_reference.status,
        "error_message": run_reference.error_message,
        "reason": run_reference.reason,
        "product_summary": _jsonable(run_reference.product_summary),
        "backend_name": run_reference.backend_name,
        "backend_status": run_reference.backend_status,
        "backend_authoritative": run_reference.backend_authoritative,
        "evidence_class": run_reference.evidence_class,
        "cache_state": run_reference.cache_state,
        "runtime_status": run_reference.runtime_status,
        "label_source": run_reference.label_source,
        "degradation_reason": run_reference.degradation_reason,
        "degraded_from": list(run_reference.degraded_from),
        "backend_real_active": run_reference.backend_real_active,
        "certification_allowed": run_reference.certification_allowed,
        "contributors": _jsonable(run_reference.contributors),
    }


def _deserialize_run_reference(
    payload: Mapping[str, Any] | None,
    result_blob: Any,
) -> RunReference | None:
    if payload is None:
        return None
    product_summary = payload.get("product_summary", {})
    if isinstance(product_summary, Mapping):
        product_summary = coating_summary_with_grounded_authority(product_summary)
    else:
        product_summary = {}
    reference = RunReference(
        status=str(payload["status"]),
        error_message=str(payload.get("error_message", "")),
        reason=str(payload.get("reason", "")),
        trace=result_blob,
        product_summary=product_summary,
        backend_name=(
            str(payload["backend_name"])
            if payload.get("backend_name") is not None
            else None
        ),
        backend_status=(
            str(payload["backend_status"])
            if payload.get("backend_status") is not None
            else None
        ),
        backend_authoritative=payload.get("backend_authoritative"),
        evidence_class=(
            str(payload["evidence_class"])
            if payload.get("evidence_class") is not None
            else None
        ),
        cache_state=(
            str(payload["cache_state"])
            if payload.get("cache_state") is not None
            else None
        ),
        runtime_status=(
            str(payload["runtime_status"])
            if payload.get("runtime_status") is not None
            else None
        ),
        label_source=(
            str(payload["label_source"])
            if payload.get("label_source") is not None
            else None
        ),
        degradation_reason=(
            str(payload["degradation_reason"])
            if payload.get("degradation_reason") is not None
            else None
        ),
        degraded_from=tuple(str(item) for item in payload.get("degraded_from", ())),
        backend_real_active=payload.get("backend_real_active"),
        certification_allowed=payload.get("certification_allowed"),
        contributors=tuple(
            dict(item) for item in payload.get("contributors", ())
        ),
    )
    for field in ("evidence_class", "certification_allowed"):
        if payload.get(field) is None:
            object.__setattr__(reference, field, None)
    return reference


def _result_blob(
    scored_result: ScoredResult,
    *,
    shared_status_payloads: Mapping[str, Any] | None = None,
) -> Any:
    if hasattr(scored_result, "result_blob"):
        result_blob = _jsonable(getattr(scored_result, "result_blob"))
    elif scored_result.run_reference is None:
        result_blob = None
    else:
        try:
            result_blob = _jsonable(scored_result.run_reference.trace)
        except (TypeError, ValueError):
            result_blob = _storage_run_reference_trace(scored_result.run_reference)
    return _wrap_result_blob(result_blob, shared_status_payloads)


def _wrap_result_blob(
    result_blob: Any,
    shared_status_payloads: Mapping[str, Any] | None,
) -> Any:
    if not shared_status_payloads:
        return result_blob
    return {
        _RESULT_BLOB_ENVELOPE_KEY: {
            "trace": result_blob,
            _RESULT_BLOB_SHARED_STATUS_PAYLOADS_KEY: dict(
                shared_status_payloads
            ),
        }
    }


def _deserialize_result_blob(
    payload: Any,
) -> tuple[Any, Mapping[str, Any] | None]:
    if not isinstance(payload, MappingABC) or _RESULT_BLOB_ENVELOPE_KEY not in payload:
        return payload, None
    envelope = payload[_RESULT_BLOB_ENVELOPE_KEY]
    if not isinstance(envelope, MappingABC) or "trace" not in envelope:
        raise ResultStoreSchemaError(
            "optimizer result-store payload envelope is malformed"
        )
    shared_status_payloads = envelope.get(
        _RESULT_BLOB_SHARED_STATUS_PAYLOADS_KEY,
        {},
    )
    if not isinstance(shared_status_payloads, MappingABC):
        raise ResultStoreSchemaError(
            "optimizer result-store shared status payloads are malformed"
        )
    return envelope["trace"], shared_status_payloads


def _encode_result_payload(
    margins: Mapping[str, GateMargin | Mapping[str, Any]],
    result_blob: ScoredResult | Any,
) -> tuple[dict[str, dict[str, Any]], Any]:
    shared_status_payloads: dict[str, Any] = {}
    shared_status_payload_ids: dict[int, tuple[Any, str, Any]] = {}
    serialized_margins = _serialize_margins(
        margins,
        shared_status_payloads=shared_status_payloads,
        shared_status_payload_ids=shared_status_payload_ids,
    )
    if isinstance(result_blob, ScoredResult):
        serialized_result_blob = _result_blob(
            result_blob,
            shared_status_payloads=shared_status_payloads,
        )
    else:
        serialized_result_blob = _wrap_result_blob(
            _jsonable(result_blob),
            shared_status_payloads,
        )
    return serialized_margins, serialized_result_blob


def _decode_result_payload(
    margins_payload: Any,
    result_blob_payload: Any,
) -> tuple[dict[str, GateMargin], Any]:
    try:
        decoded_margins = (
            _json_load(margins_payload)
            if isinstance(margins_payload, str)
            else margins_payload
        )
    except (TypeError, ValueError):
        # Malformed legacy margin cells have historically failed closed to an
        # empty margin map. Keep that contract; malformed references inside a
        # valid payload still raise ResultStoreSchemaError below.
        decoded_margins = margins_payload
    try:
        decoded_result_blob = (
            _json_load(result_blob_payload)
            if isinstance(result_blob_payload, str)
            else result_blob_payload
        )
    except (TypeError, ValueError) as exc:
        raise ResultStoreSchemaError(
            "optimizer result-store payload is malformed"
        ) from exc
    result_blob, shared_status_payloads = _deserialize_result_blob(
        decoded_result_blob
    )
    margins = _deserialize_grounding_margins(
        decoded_margins,
        shared_status_payloads=shared_status_payloads,
    )
    return margins, result_blob


def _storage_run_reference_trace(run_reference: RunReference) -> dict[str, Any]:
    trace: dict[str, Any] = {}
    source_trace = (
        run_reference.trace
        if isinstance(run_reference.trace, Mapping)
        else {}
    )
    for key in (
        "vapor_pressure_source_report",
        "vapor_pressure_provider_id",
        "vapor_pressure_fallback_provider_id",
        "allow_fallback_vapor",
        "force_builtin_vapor_pressure",
        "builtin_fallback",
        "kernel_fallback_used",
        "evidence_rank",
        "proof_rank",
        "proof_grade",
        "refusal_reason",
        "refusal_diagnostic",
    ):
        if key in source_trace:
            trace[key] = _jsonable(source_trace[key])
    if run_reference.backend_status is not None:
        trace["backend_status"] = run_reference.backend_status
    if run_reference.backend_authoritative is not None:
        trace["backend_authoritative"] = run_reference.backend_authoritative
    for key in (
        "backend_name",
        "evidence_class",
        "cache_state",
        "runtime_status",
        "label_source",
        "degradation_reason",
        "backend_real_active",
        "certification_allowed",
    ):
        value = getattr(run_reference, key)
        if value is not None:
            trace[key] = value
    if run_reference.degraded_from:
        trace["degraded_from"] = list(run_reference.degraded_from)
    if run_reference.contributors:
        trace["contributors"] = _jsonable(run_reference.contributors)
    return trace


def _jsonable(value: Any) -> Any:
    """Convert stored result values using the cache's established JSON boundary."""
    value_type = type(value)
    if value_type is dict:
        return {str(key): _jsonable(item) for key, item in value.items()}
    if value_type in (set, frozenset):
        return sorted((_jsonable(item) for item in value), key=repr)
    if value_type is tuple:
        return [_jsonable(item) for item in value]
    if value_type is list:
        return [_jsonable(item) for item in value]
    if value_type is float:
        return value if math.isfinite(value) else str(value)
    if value_type in (str, int, bool, type(None)):
        return value
    # The stored result tree is made of built-ins; keep custom Mapping and
    # sequence implementations compatible through these slower fallbacks.
    if isinstance(value, MappingABC):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted((_jsonable(item) for item in value), key=repr)
    if isinstance(value, tuple):
        return [_jsonable(item) for item in value]
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        return str(value)
    return value


def _strict_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        if value in (0, 1):
            return bool(value)
        return False
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1"}:
            return True
        if normalized in {"false", "0"}:
            return False
        return False
    return False


def _canonical_json(value: Any) -> str:
    return canonical_json_dumps(normalize_canonical_value(value))


def _json_dump(value: Any) -> str:
    return _result_json_encoder().encode(value)


def _result_json_encoder() -> json.JSONEncoder:
    return json.JSONEncoder(
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _result_column_limit_bytes(conn: sqlite3.Connection) -> int:
    return int(conn.getlimit(sqlite3.SQLITE_LIMIT_LENGTH))


def _checked_result_column_text(
    column: str,
    value: str,
    limit_bytes: int,
) -> str:
    size_bytes = len(value.encode("utf-8"))
    if size_bytes > limit_bytes:
        _reject_result_column_size(column, size_bytes, limit_bytes)
    return value


def _json_dump_column(
    column: str,
    value: Any,
    limit_bytes: int,
) -> str:
    encoder = _result_json_encoder()
    chunks: list[str] = []
    size_bytes = 0
    exceeds_limit = False
    for chunk in encoder.iterencode(value):
        size_bytes += len(chunk.encode("utf-8"))
        if size_bytes > limit_bytes:
            exceeds_limit = True
            chunks.clear()
        elif not exceeds_limit:
            chunks.append(chunk)
    if exceeds_limit:
        _reject_result_column_size(column, size_bytes, limit_bytes)
    return "".join(chunks)


def _reject_result_column_size(
    column: str,
    size_bytes: int,
    limit_bytes: int,
) -> None:
    # SQLite's default SQLITE_MAX_LENGTH is 1,000,000,000 bytes; Python's
    # sqlite3 binding can raise OverflowError above INT_MAX before SQLite's
    # configured column limit can provide a useful rejection.
    raise ResultStoreWriteRejected((
        "result_column_payload_too_large: "
        f"column={column} size_bytes={size_bytes} limit_bytes={limit_bytes}",
    ))


def _json_load(value: str) -> Any:
    return json.loads(value)


def _json_number(value: float, label: str) -> float | str:
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} is not numeric") from exc
    if math.isnan(numeric):
        raise ValueError(f"{label} is NaN")
    if math.isinf(numeric):
        return "+inf" if numeric > 0.0 else "-inf"
    return numeric


def _decode_json_number(value: Any, label: str) -> float:
    if value == "+inf":
        return math.inf
    if value == "-inf":
        return -math.inf
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} is not numeric") from exc
    if not math.isfinite(numeric):
        raise ValueError(f"{label} is non-finite")
    return numeric


ResultsStore = ResultStore
