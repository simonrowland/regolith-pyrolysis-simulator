from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import merge_grind_cache
from scripts.analyze_dose_cache_study import load_provenance, summarize
from scripts.prune_reduced_real_cache import main as prune_reduced_real_cache_main
from scripts.seed_reduced_real_cache import (
    CacheMergeCollision,
    CacheSourceRowInvalid,
    CacheSourceSchemaMismatch,
    payload_count,
    seed_cache,
    validate_source_schema,
)
import simulator.reduced_real_determinism as rrd
from simulator.corpus_version import current_corpus_version
from simulator.optimize.evaluate import _cache_trace_payload
from simulator.reduced_real_determinism import (
    PT1_EQUILIBRIUM_TABLE,
    PT1_METADATA_TABLE,
    PT1_LEGACY_STORE_SCHEMA_VERSION,
    PT1_STORE_SCHEMA_VERSION,
    SCHEMA_VERSION,
    PT1PersistentEquilibriumStore,
    canonical_json_bytes,
)


def _put_cache_row(db_path: Path, *, tag: str) -> str:
    key = {
        "artifact": "freeze_gate_curve",
        "code_version": "test",
        "data_digests": {"fixture": "v1"},
        "schema_version": "test",
        "tag": tag,
    }
    payload = {
        "curve": {
            "source": "unit-test:seed-cache",
            "status": "ok",
            "solidus_T_C": 1200.0,
            "liquidus_T_C": 1300.0,
            "path": [
                {"temperature_C": 1200.0, "liquid_fraction": 0.0},
                {"temperature_C": 1300.0, "liquid_fraction": 1.0},
            ],
            "is_liquidus_floor": False,
            "tag": tag,
        },
    }
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    PT1PersistentEquilibriumStore(db_path).put(
        artifact="freeze_gate_curve",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
    )
    return key_hash


def _replace_gate_payload_with_null(db_path: Path) -> None:
    payload_bytes = canonical_json_bytes(None)
    with sqlite3.connect(db_path) as con:
        con.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_bytes = ?, payload_sha256 = ?, payload_codec_version = ?",
            (
                sqlite3.Binary(payload_bytes),
                hashlib.sha256(payload_bytes).hexdigest(),
                rrd._payload_codec_version("freeze_gate_curve"),
            ),
        )


def _put_real_equilibrium_cache_row(db_path: Path) -> None:
    key = {
        "schema_version": SCHEMA_VERSION,
        "namespace_id": "alphamelts:equilibrium-composite",
        "artifact": "equilibrium_post_record",
        "intent": "EQUILIBRIUM",
        "vapor_pressure_provider_selection": "builtin-vapor-pressure",
        "code_version": "test",
        "data_digests": {},
    }
    payload = {
        "authority": {
            "schema": "reduced-real-authority-v1",
            "evidence_class": "melts",
            "backend_family": "alphamelts",
            "backend": {
                "backend_name": "AlphaMELTSBackend",
                "backend_class": (
                    "simulator.melt_backend.alphamelts.AlphaMELTSBackend"
                ),
            },
            "provider": {
                "resolved_provider_id": "alphamelts-diagnostic",
                "resolved_role": "authoritative",
                "authoritative_provider_id": "alphamelts-diagnostic",
                "fallback_provider_id": None,
            },
            "vapor_pressure": {
                "resolved_provider_id": "builtin-vapor-pressure",
                "resolved_role": "authoritative",
                "authoritative_provider_id": "builtin-vapor-pressure",
                "fallback_provider_id": None,
                "fallback_allowed": False,
            },
        },
        "equilibrium_result": {"status": "ok"},
        "last_vapor_pressures_source": {"Na": "builtin_authoritative"},
    }
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    PT1PersistentEquilibriumStore(db_path).put(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=hashlib.sha256(key_bytes).hexdigest(),
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
    )


def _put_equilibrium_result_cache_row(db_path: Path) -> None:
    key = {
        "schema_version": SCHEMA_VERSION,
        "namespace_id": "magemin:equilibrium-composite",
        "artifact": "equilibrium_result",
        "intent": "EQUILIBRIUM",
        "code_version": "test",
        "data_digests": {},
    }
    payload = {
        "equilibrium_result": {"status": "ok"},
        "last_vapor_pressures_source": {"Na": "builtin_authoritative"},
    }
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    PT1PersistentEquilibriumStore(db_path).put(
        artifact="equilibrium_result",
        key=key,
        key_bytes=key_bytes,
        key_hash=hashlib.sha256(key_bytes).hexdigest(),
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
    )


def _replayable_equilibrium_payload(*, tag: str | None = None):
    from tests.test_reduced_real_pt0_determinism import (
        _pt0_equilibrium_capture_context,
    )

    capture = rrd.PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(capture)
    sim._last_vapor_pressures_source = {"Na": "builtin_authoritative"}
    key = capture._equilibrium_key(sim)
    if tag is not None:
        key["code_version"] = f"test:{tag}"
    payload = rrd.equilibrium_payload(sim, result)
    return key, payload


def _put_replayable_equilibrium_cache_row(
    db_path: Path,
    *,
    tag: str | None = None,
) -> str:
    """Persist a production-serialized equilibrium replay payload."""

    key, payload = _replayable_equilibrium_payload(tag=tag)
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    PT1PersistentEquilibriumStore(db_path).put(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
    )
    return key_hash


def _put_unversioned_equilibrium_cache_row(db_path: Path, *, tag: str):
    key = {
        "namespace_id": "magemin:equilibrium-composite",
        "artifact": "equilibrium_result",
        "intent": "EQUILIBRIUM",
        "vapor_pressure_provider_selection": "builtin-vapor-pressure",
        "controls": {
            "T_K": 1500.0,
            "pressure_bar": 0.01,
            "pO2_bar": 1.0e-6,
        },
        "composition_mol_fraction": [["SiO2", 0.45], ["FeO", 0.10]],
        "tag": tag,
    }
    payload = {"tag": tag}
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    payload_hash = hashlib.sha256(payload_bytes).hexdigest()
    PT1PersistentEquilibriumStore(db_path).put(
        artifact="equilibrium_result",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=payload_hash,
    )
    return key, payload, key_bytes, key_hash


def _run_reduced_real_prune(capsys, *args: object) -> dict[str, object]:
    assert prune_reduced_real_cache_main([str(arg) for arg in args]) == 0
    return json.loads(capsys.readouterr().out)


def test_reduced_real_prune_is_dry_by_default_and_deletes_only_stale_codecs(
    tmp_path: Path,
    capsys,
) -> None:
    db_path = tmp_path / "reduced-real-prune.sqlite"
    wal_connection = sqlite3.connect(db_path)
    assert (
        wal_connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    )
    freeze_artifact = "freeze_gate_curve"
    equilibrium_artifact = "equilibrium_post_record"
    freeze_version = rrd._payload_codec_version(freeze_artifact)
    equilibrium_version = rrd._payload_codec_version(equilibrium_artifact)
    assert freeze_version is not None
    assert equilibrium_version is not None
    rows = (
        (freeze_artifact, "freeze-current", freeze_version),
        (freeze_artifact, "freeze-missing", None),
        (freeze_artifact, "freeze-stale", freeze_version - 1),
        (equilibrium_artifact, "equilibrium-current", equilibrium_version),
        (
            equilibrium_artifact,
            "equilibrium-current-undecodable",
            equilibrium_version,
        ),
        (equilibrium_artifact, "equilibrium-missing", None),
        (equilibrium_artifact, "equilibrium-stale", equilibrium_version - 1),
    )
    row_hashes: dict[tuple[str, str], str] = {}
    for artifact, tag, _version in rows:
        if artifact == "freeze_gate_curve":
            row_hashes[(artifact, tag)] = _put_cache_row(db_path, tag=tag)
        else:
            row_hashes[(artifact, tag)] = _put_replayable_equilibrium_cache_row(
                db_path, tag=tag
            )
    (
        unversioned_key,
        unversioned_payload,
        unversioned_key_bytes,
        unversioned_key_hash,
    ) = _put_unversioned_equilibrium_cache_row(db_path, tag="unversioned")

    with sqlite3.connect(db_path) as conn:
        for artifact, tag, version in rows:
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET payload_codec_version = ? WHERE key_hash = ?",
                (version, row_hashes[(artifact, tag)]),
            )
        malformed_payload_bytes = sqlite3.Binary(b"{")
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_bytes = ?, payload_sha256 = ? WHERE key_hash = ?",
            (
                malformed_payload_bytes,
                hashlib.sha256(bytes(malformed_payload_bytes)).hexdigest(),
                row_hashes[(equilibrium_artifact, "equilibrium-current-undecodable")],
            ),
        )

    assert Path(f"{db_path}-wal").exists()
    assert Path(f"{db_path}-shm").exists()
    row_count_before = payload_count(db_path)
    dry_run = _run_reduced_real_prune(capsys, db_path)
    assert dry_run["dry_run"] is True
    assert dry_run["rows_by_artifact"] == {
        freeze_artifact: 3,
        equilibrium_artifact: 4,
    }
    assert dry_run["matched_by_artifact"] == {
        freeze_artifact: 2,
        equilibrium_artifact: 2,
    }
    assert dry_run["deleted_by_artifact"] == {
        freeze_artifact: 0,
        equilibrium_artifact: 0,
    }
    assert payload_count(db_path) == row_count_before

    applied = _run_reduced_real_prune(capsys, db_path, "--apply")
    assert applied["apply"] is True
    assert applied["deleted_by_artifact"] == {
        freeze_artifact: 2,
        equilibrium_artifact: 2,
    }
    assert applied["vacuumed"] is True
    assert payload_count(db_path) == 4

    store = PT1PersistentEquilibriumStore(db_path)
    with sqlite3.connect(db_path) as conn:
        remaining_hashes = {
            str(row[0])
            for row in conn.execute(
                f"SELECT key_hash FROM {PT1_EQUILIBRIUM_TABLE}"
            )
        }
        assert conn.execute(
            f"SELECT count(*) FROM {PT1_EQUILIBRIUM_TABLE} "
            "WHERE artifact = 'equilibrium_result'"
        ).fetchone()[0] == 1
    assert remaining_hashes == {
        row_hashes[(freeze_artifact, "freeze-current")],
        row_hashes[(equilibrium_artifact, "equilibrium-current")],
        row_hashes[(equilibrium_artifact, "equilibrium-current-undecodable")],
        unversioned_key_hash,
    }
    with sqlite3.connect(db_path) as conn:
        undecodable_row = conn.execute(
            f"SELECT key_bytes, payload_bytes, payload_codec_version "
            f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (row_hashes[(equilibrium_artifact, "equilibrium-current-undecodable")],),
        ).fetchone()
    assert undecodable_row is not None
    undecodable_key_bytes = bytes(undecodable_row[0])
    assert bytes(undecodable_row[1]) == b"{"
    assert undecodable_row[2] == equilibrium_version
    with pytest.raises(rrd.PT1PersistentStoreCorrupt):
        store.get(
            artifact=equilibrium_artifact,
            key=json.loads(undecodable_key_bytes.decode("utf-8")),
            key_bytes=undecodable_key_bytes,
            key_hash=row_hashes[
                (equilibrium_artifact, "equilibrium-current-undecodable")
            ],
        )
    for artifact, tag in (
        (freeze_artifact, "freeze-current"),
        (equilibrium_artifact, "equilibrium-current"),
    ):
        with sqlite3.connect(db_path) as conn:
            key_bytes = bytes(conn.execute(
                f"SELECT key_bytes FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                (row_hashes[(artifact, tag)],),
            ).fetchone()[0])
        key = json.loads(key_bytes.decode("utf-8"))
        entry = store.get(
            artifact=artifact,
            key=key,
            key_bytes=key_bytes,
            key_hash=row_hashes[(artifact, tag)],
        )
        assert entry is not None

    unversioned_entry = store.get(
        artifact="equilibrium_result",
        key=unversioned_key,
        key_bytes=unversioned_key_bytes,
        key_hash=unversioned_key_hash,
    )
    assert unversioned_entry is not None
    assert unversioned_entry["payload"] == unversioned_payload

    conflicting_payload = {"tag": "conflicting-unversioned"}
    conflicting_payload_bytes = canonical_json_bytes(conflicting_payload)
    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="payload conflict for identical cache key: equilibrium_result",
    ):
        store.put(
            artifact="equilibrium_result",
            key=unversioned_key,
            key_bytes=unversioned_key_bytes,
            key_hash=unversioned_key_hash,
            payload=conflicting_payload,
            payload_bytes=conflicting_payload_bytes,
            payload_hash=hashlib.sha256(conflicting_payload_bytes).hexdigest(),
        )
    wal_connection.close()


def test_reduced_real_prune_handles_pre_stamp_schema(
    tmp_path: Path,
    capsys,
) -> None:
    db_path = tmp_path / "reduced-real-pre-stamp.sqlite"
    _put_cache_row(db_path, tag="pre-stamp-freeze")
    _put_replayable_equilibrium_cache_row(
        db_path,
        tag="pre-stamp-equilibrium",
    )
    (
        unversioned_key,
        unversioned_payload,
        unversioned_key_bytes,
        unversioned_key_hash,
    ) = _put_unversioned_equilibrium_cache_row(db_path, tag="pre-stamp-legacy")

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN payload_codec_version"
        )
        columns = {
            str(row[1])
            for row in conn.execute(
                f"PRAGMA table_info({PT1_EQUILIBRIUM_TABLE})"
            )
        }
    assert "payload_codec_version" not in columns

    dry_run = _run_reduced_real_prune(capsys, db_path)
    assert dry_run["rows_by_artifact"] == {
        "freeze_gate_curve": 1,
        "equilibrium_post_record": 1,
    }
    assert dry_run["matched_by_artifact"] == {
        "freeze_gate_curve": 1,
        "equilibrium_post_record": 1,
    }
    assert dry_run["deleted_by_artifact"] == {
        "freeze_gate_curve": 0,
        "equilibrium_post_record": 0,
    }

    applied = _run_reduced_real_prune(capsys, db_path, "--apply")
    assert applied["deleted_by_artifact"] == {
        "freeze_gate_curve": 1,
        "equilibrium_post_record": 1,
    }
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        remaining = {
            str(row["key_hash"]): str(row["artifact"])
            for row in conn.execute(
                f"SELECT key_hash, artifact FROM {PT1_EQUILIBRIUM_TABLE}"
            )
        }
    assert remaining == {unversioned_key_hash: "equilibrium_result"}

    store = PT1PersistentEquilibriumStore(db_path)
    entry = store.get(
        artifact="equilibrium_result",
        key=unversioned_key,
        key_bytes=unversioned_key_bytes,
        key_hash=unversioned_key_hash,
    )
    assert entry is not None
    assert entry["payload"] == unversioned_payload


def test_reduced_real_prune_reports_delete_when_vacuum_fails_and_retries(
    tmp_path: Path,
    capsys,
    monkeypatch,
) -> None:
    db_path = tmp_path / "reduced-real-vacuum-retry.sqlite"
    _put_cache_row(db_path, tag="vacuum-retry")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = NULL"
        )

    real_vacuum = rrd._vacuum_pt1_cache
    vacuum_calls = 0

    def fail_once(connection) -> None:
        nonlocal vacuum_calls
        vacuum_calls += 1
        if vacuum_calls == 1:
            raise sqlite3.OperationalError("disk full")
        real_vacuum(connection)

    monkeypatch.setattr(rrd, "_vacuum_pt1_cache", fail_once)

    assert prune_reduced_real_cache_main([str(db_path), "--apply"]) == 1
    failed_output = capsys.readouterr()
    failed_summary = json.loads(failed_output.out)
    assert failed_summary["deleted_by_artifact"]["freeze_gate_curve"] == 1
    assert "deleted 1, vacuum failed: OperationalError: disk full" in (
        failed_output.err
    )
    assert payload_count(db_path) == 0

    assert prune_reduced_real_cache_main([str(db_path), "--apply"]) == 0
    retry_summary = json.loads(capsys.readouterr().out)
    assert vacuum_calls == 2
    assert retry_summary["deleted_by_artifact"] == {
        "freeze_gate_curve": 0,
        "equilibrium_post_record": 0,
    }
    assert retry_summary["vacuumed"] is True


def test_reduced_real_prune_dry_run_reads_one_snapshot(
    tmp_path: Path,
    monkeypatch,
) -> None:
    db_path = tmp_path / "reduced-real-read-snapshot.sqlite"
    _put_cache_row(db_path, tag="read-snapshot")
    real_connect = sqlite3.connect
    read_transaction_states: list[bool] = []

    class TrackingConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql.lstrip().upper().startswith(("SELECT", "PRAGMA")):
                read_transaction_states.append(self.in_transaction)
            return super().execute(sql, parameters)

    def tracking_connect(*args, **kwargs):
        return real_connect(*args, factory=TrackingConnection, **kwargs)

    monkeypatch.setattr(rrd.sqlite3, "connect", tracking_connect)

    result = rrd._prune_pt1_payload_codec_rows(db_path)

    assert result["dry_run"] is True
    assert read_transaction_states
    assert all(read_transaction_states)


def test_reduced_real_prune_dry_run_does_not_checkpoint_leftover_wal(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "reduced-real-leftover-wal.sqlite"
    _put_cache_row(db_path, tag="leftover-wal")

    connection = sqlite3.connect(db_path)
    assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    connection.execute("PRAGMA wal_autocheckpoint=0")
    connection.execute(
        f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
        "SET payload_codec_version = NULL"
    )
    connection.commit()

    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    database_before = db_path.read_bytes()
    wal_before = wal_path.read_bytes()
    shm_before = shm_path.read_bytes()
    connection.close()

    # Recreate a committed WAL state after the last connection closes, so the
    # dry-run tool is the only connection that opens this database.
    db_path.write_bytes(database_before)
    wal_path.write_bytes(wal_before)
    shm_path.write_bytes(shm_before)
    assert wal_path.exists()

    result = rrd._prune_pt1_payload_codec_rows(db_path)

    assert result["matched_by_artifact"]["freeze_gate_curve"] == 1
    assert db_path.read_bytes() == database_before
    assert wal_path.read_bytes() == wal_before


def test_reduced_real_prune_refuses_unsupported_schema_metadata_without_changes(
    tmp_path: Path,
    capsys,
) -> None:
    db_path = tmp_path / "reduced-real-unsupported-schema.sqlite"
    key_hash = _put_cache_row(db_path, tag="unsupported-schema")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = NULL WHERE key_hash = ?",
            (key_hash,),
        )
        conn.execute(
            f"UPDATE {PT1_METADATA_TABLE} SET value = ? WHERE key = ?",
            ("pt1-reduced-real-equilibrium-store-v1", "store_schema_version"),
        )

    with sqlite3.connect(db_path) as conn:
        rows_before = conn.execute(
            f"SELECT * FROM {PT1_EQUILIBRIUM_TABLE} ORDER BY key_hash"
        ).fetchall()

    for args in ((db_path,), (db_path, "--apply")):
        assert prune_reduced_real_cache_main([str(arg) for arg in args]) == 1
        output = capsys.readouterr()
        assert "persistent store schema version drift" in output.err
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(
                f"SELECT * FROM {PT1_EQUILIBRIUM_TABLE} ORDER BY key_hash"
            ).fetchall() == rows_before
            assert conn.execute(
                f"SELECT value FROM {PT1_METADATA_TABLE} WHERE key = ?",
                ("store_schema_version",),
            ).fetchone()[0] == "pt1-reduced-real-equilibrium-store-v1"


def test_reduced_real_prune_refuses_null_schema_metadata_without_changes(
    tmp_path: Path,
    capsys,
) -> None:
    db_path = tmp_path / "reduced-real-null-schema.sqlite"
    _put_cache_row(db_path, tag="null-schema")
    with sqlite3.connect(db_path) as conn:
        conn.execute(f"DROP TABLE {PT1_METADATA_TABLE}")
        conn.execute(
            f"CREATE TABLE {PT1_METADATA_TABLE} (key TEXT PRIMARY KEY, value TEXT)"
        )
        conn.execute(
            f"INSERT INTO {PT1_METADATA_TABLE} (key, value) VALUES (?, NULL)",
            ("store_schema_version",),
        )
        rows_before = conn.execute(
            f"SELECT * FROM {PT1_EQUILIBRIUM_TABLE} ORDER BY key_hash"
        ).fetchall()

    sha_before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    for args in ((db_path,), (db_path, "--apply")):
        assert prune_reduced_real_cache_main([str(arg) for arg in args]) == 1
        output = capsys.readouterr()
        assert "persistent store schema version drift" in output.err
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(
                f"SELECT * FROM {PT1_EQUILIBRIUM_TABLE} ORDER BY key_hash"
            ).fetchall() == rows_before
            assert conn.execute(
                f"SELECT value FROM {PT1_METADATA_TABLE} WHERE key = ?",
                ("store_schema_version",),
            ).fetchone()[0] is None
        assert hashlib.sha256(db_path.read_bytes()).hexdigest() == sha_before


@pytest.mark.parametrize(
    ("invalid_codec_stamp", "expected_error"),
    (
        (0, "PT-1 row payload codec stamp is unknown: 0"),
        (
            1.5,
            "PT-1 cache source row invalid storage types: "
            "fields=payload_codec_version",
        ),
    ),
)
def test_reduced_real_unversioned_corrupt_stamp_refused_across_paths(
    tmp_path: Path,
    capsys,
    invalid_codec_stamp: int | float,
    expected_error: str,
) -> None:
    db_path = tmp_path / "reduced-real-unversioned-corrupt-codec.sqlite"
    freeze_hash = _put_cache_row(db_path, tag="stale-freeze")
    (
        key,
        payload,
        key_bytes,
        equilibrium_hash,
    ) = _put_unversioned_equilibrium_cache_row(
        db_path,
        tag="corrupt-stamp",
    )
    current_freeze_version = rrd._payload_codec_version("freeze_gate_curve")
    assert current_freeze_version is not None
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = ? WHERE artifact = ?",
            (invalid_codec_stamp, "equilibrium_result"),
        )
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = ? WHERE key_hash = ?",
            (current_freeze_version - 1, freeze_hash),
        )
        rows_before = conn.execute(
            f"SELECT artifact, payload_codec_version FROM "
            f"{PT1_EQUILIBRIUM_TABLE} ORDER BY artifact"
        ).fetchall()
        conn.row_factory = sqlite3.Row
        stored_row = conn.execute(
            f"SELECT * FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (equilibrium_hash,),
        ).fetchone()
        table_columns = set(
            rrd._pt1_table_columns(conn, PT1_EQUILIBRIUM_TABLE)
        )
    assert rows_before == [
        ("equilibrium_result", invalid_codec_stamp),
        ("freeze_gate_curve", current_freeze_version - 1),
    ]
    assert stored_row is not None

    def assert_refusal(action) -> None:
        with pytest.raises(rrd.PT1PersistentStoreCorrupt) as exc_info:
            action()
        message = str(exc_info.value)
        if invalid_codec_stamp == 0:
            assert message.startswith(f"{expected_error}: ")
            assert message.endswith(equilibrium_hash)
        else:
            assert message == expected_error

    assert_refusal(
        lambda: rrd._gate_row_for_write(
            {
                "artifact": "equilibrium_result",
                "payload_codec_version": invalid_codec_stamp,
                "key_hash": equilibrium_hash,
            }
        )
    )

    payload_bytes = canonical_json_bytes(payload)
    assert_refusal(
        lambda: rrd._admit_stored_row(
            {
                "artifact": "equilibrium_result",
                "payload_codec_version": invalid_codec_stamp,
                "key_hash": equilibrium_hash,
                "key": key,
                "key_bytes": key_bytes,
                "payload": payload,
                "payload_hash": hashlib.sha256(payload_bytes).hexdigest(),
                "repair_notices_json": None,
                "law_disclosures": None,
            },
            store_kind="pt0",
            validate_physics_bucket_index=False,
        )
    )
    assert_refusal(
        lambda: rrd._admit_stored_row(
            stored_row,
            store_kind="pt1",
            scope="key",
            key_only=True,
            table_columns=table_columns,
        )
    )

    sha_before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    for args in ((db_path,), (db_path, "--apply")):
        assert prune_reduced_real_cache_main([str(arg) for arg in args]) == 1
        output = capsys.readouterr()
        assert expected_error in output.err
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(
                f"SELECT artifact, payload_codec_version FROM "
                f"{PT1_EQUILIBRIUM_TABLE} ORDER BY artifact"
            ).fetchall() == rows_before
        assert hashlib.sha256(db_path.read_bytes()).hexdigest() == sha_before


def test_reduced_real_prune_accepts_legacy_key_only_layout(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "reduced-real-legacy-key-only.sqlite"
    key_bytes = canonical_json_bytes({"artifact": "equilibrium_result"})
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"CREATE TABLE {PT1_EQUILIBRIUM_TABLE} ("
            "key_hash TEXT PRIMARY KEY, key_sha256 TEXT, key_bytes BLOB, "
            "engine_version TEXT, corpus_version TEXT)"
        )
        conn.execute(
            f"INSERT INTO {PT1_EQUILIBRIUM_TABLE} VALUES (?, ?, ?, ?, ?)",
            (key_hash, key_hash, key_bytes, "engine", None),
        )

    result = rrd._prune_pt1_payload_codec_rows(db_path)

    assert not any(result["matched_by_artifact"].values())
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            f"SELECT key_hash, key_bytes FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchall() == [(key_hash, key_bytes)]


@pytest.mark.parametrize(
    ("columns", "message"),
    (
        (
            "key_hash TEXT, payload_codec_version INTEGER "
            "GENERATED ALWAYS AS (0) VIRTUAL",
            "hidden or generated column",
        ),
        ("KEY_HASH TEXT", "non-canonical column spelling"),
        ("PAYLOAD_BYTES BLOB", "non-canonical column spelling"),
    ),
    ids=("generated", "known-case-variant", "payload-bytes-without-artifact"),
)
def test_pt1_table_columns_rejects_hidden_and_noncanonical_columns(
    tmp_path: Path,
    columns: str,
    message: str,
) -> None:
    db_path = tmp_path / "invalid-pt1-schema.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            f"CREATE TABLE {PT1_EQUILIBRIUM_TABLE} ({columns})"
        )

        with pytest.raises(rrd.PT1PersistentStoreCorrupt, match=message):
            rrd._pt1_table_columns(conn, PT1_EQUILIBRIUM_TABLE)


def test_pt1_table_columns_accepts_unknown_extra_on_current_layout(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "pt1-unknown-extra.sqlite"
    store = PT1PersistentEquilibriumStore(db_path)
    with store._connect() as conn:
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN custom_extension TEXT"
        )
        columns = rrd._pt1_table_columns(conn, PT1_EQUILIBRIUM_TABLE)

    assert "custom_extension" in columns


def test_reduced_real_prune_refuses_generated_codec_column_before_apply_mutations(
    tmp_path: Path,
    capsys,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "generated-codec-column.sqlite"
    key_hash = _put_cache_row(db_path, tag="generated-codec")
    current_version = rrd._payload_codec_version("freeze_gate_curve")
    assert current_version is not None
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN payload_codec_version"
        )
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN payload_codec_version INTEGER "
            f"GENERATED ALWAYS AS ({current_version}) VIRTUAL"
        )
        rows_before = conn.execute(
            f"SELECT key_hash, artifact, payload_codec_version "
            f"FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchall()
    digest_before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    vacuum_calls: list[sqlite3.Connection] = []
    monkeypatch.setattr(
        rrd,
        "_vacuum_pt1_cache",
        lambda connection: vacuum_calls.append(connection),
    )

    for args in ((db_path,), (db_path, "--apply")):
        assert prune_reduced_real_cache_main([str(arg) for arg in args]) == 1
        output = capsys.readouterr()
        assert "hidden or generated column" in output.err
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(
                f"SELECT key_hash, artifact, payload_codec_version "
                f"FROM {PT1_EQUILIBRIUM_TABLE}"
            ).fetchall() == rows_before
        assert hashlib.sha256(db_path.read_bytes()).hexdigest() == digest_before
        assert rows_before == [(key_hash, "freeze_gate_curve", current_version)]
    assert vacuum_calls == []


def test_pt1_merge_copy_refuses_case_variant_disclosure_column(
    tmp_path: Path,
) -> None:
    source = tmp_path / "case-variant-disclosure.sqlite"
    target = tmp_path / "case-variant-disclosure-target.sqlite"
    key_hash = _put_cache_row(source, tag="case-variant-disclosure")
    with sqlite3.connect(source) as conn:
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN law_disclosures_json"
        )
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN LAW_DISCLOSURES_JSON TEXT"
        )
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET LAW_DISCLOSURES_JSON = '[]'"
        )

    PT1PersistentEquilibriumStore(target)
    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="non-canonical column spelling",
    ):
        rrd._copy_pt1_equilibrium_rows(
            [source],
            target,
            require_capture_epoch_match=True,
            key_hashes=[key_hash],
        )

    assert payload_count(target) == 0


def test_pt1_merge_refuses_generated_codec_column_without_mutation(
    tmp_path: Path,
) -> None:
    source = tmp_path / "generated-codec-merge-source.sqlite"
    target = tmp_path / "generated-codec-merge-target.sqlite"
    key_hash = _put_cache_row(source, tag="generated-codec-merge")
    codec_version = rrd._payload_codec_version("freeze_gate_curve")
    assert codec_version is not None
    with sqlite3.connect(source) as conn:
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN payload_codec_version"
        )
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN payload_codec_version INTEGER "
            f"GENERATED ALWAYS AS ({codec_version}) VIRTUAL"
        )

    PT1PersistentEquilibriumStore(target)
    source_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    target_digest = hashlib.sha256(target.read_bytes()).hexdigest()
    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="hidden or generated column",
    ):
        rrd._copy_pt1_equilibrium_rows(
            [source],
            target,
            require_capture_epoch_match=True,
            key_hashes=[key_hash],
        )

    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_digest
    assert hashlib.sha256(target.read_bytes()).hexdigest() == target_digest
    assert payload_count(target) == 0


@pytest.mark.parametrize("target_kind", ("missing", "legacy"))
def test_pt1_merge_refuses_generated_source_before_target_initialization(
    tmp_path: Path,
    target_kind: str,
) -> None:
    source = tmp_path / f"generated-codec-source-{target_kind}.sqlite"
    target = tmp_path / f"generated-codec-target-{target_kind}.sqlite"
    _put_cache_row(source, tag=f"generated-codec-source-{target_kind}")
    codec_version = rrd._payload_codec_version("freeze_gate_curve")
    assert codec_version is not None
    with sqlite3.connect(source) as conn:
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN payload_codec_version"
        )
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN payload_codec_version INTEGER "
            f"GENERATED ALWAYS AS ({codec_version}) VIRTUAL"
        )

    target_digest: str | None = None
    if target_kind == "legacy":
        with sqlite3.connect(target) as conn:
            conn.execute(
                f"""
                CREATE TABLE {PT1_EQUILIBRIUM_TABLE} (
                    key_hash TEXT PRIMARY KEY,
                    artifact TEXT NOT NULL,
                    store_schema_version TEXT NOT NULL,
                    request_schema_version TEXT NOT NULL,
                    key_sha256 TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    key_bytes BLOB NOT NULL,
                    payload_bytes BLOB NOT NULL,
                    code_version TEXT NOT NULL,
                    corpus_version TEXT,
                    engine_version TEXT,
                    data_digests_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    git_dirty INTEGER NOT NULL
                )
                """
            )
        target_digest = hashlib.sha256(target.read_bytes()).hexdigest()

    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="hidden or generated column",
    ):
        rrd._copy_pt1_equilibrium_rows(
            [source],
            target,
            require_capture_epoch_match=True,
            key_hashes=[],
        )

    if target_kind == "missing":
        assert not target.exists()
    else:
        assert target_digest is not None
        assert hashlib.sha256(target.read_bytes()).hexdigest() == target_digest


@pytest.mark.parametrize("invalid_codec_stamp", (None, 1.5))
def test_reduced_real_prune_refuses_null_artifact_without_changes(
    tmp_path: Path,
    capsys,
    invalid_codec_stamp: int | float | None,
) -> None:
    db_path = tmp_path / "reduced-real-null-artifact.sqlite"
    freeze_hash = _put_cache_row(db_path, tag="stale-freeze")
    _put_equilibrium_result_cache_row(db_path)
    current_freeze_version = rrd._payload_codec_version("freeze_gate_curve")
    assert current_freeze_version is not None
    with sqlite3.connect(db_path) as conn:
        invalid_hash = conn.execute(
            f"SELECT key_hash FROM {PT1_EQUILIBRIUM_TABLE} "
            "WHERE artifact = ?",
            ("equilibrium_result",),
        ).fetchone()[0]
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = ? WHERE key_hash = ?",
            (current_freeze_version - 1, freeze_hash),
        )
        nullable_table = f"{PT1_EQUILIBRIUM_TABLE}_nullable"
        conn.execute(
            f"CREATE TABLE {nullable_table} AS "
            f"SELECT * FROM {PT1_EQUILIBRIUM_TABLE}"
        )
        conn.execute(f"DROP TABLE {PT1_EQUILIBRIUM_TABLE}")
        conn.execute(
            f"ALTER TABLE {nullable_table} "
            f"RENAME TO {PT1_EQUILIBRIUM_TABLE}"
        )
        conn.execute(
            f"CREATE UNIQUE INDEX {PT1_EQUILIBRIUM_TABLE}_key_hash_unique "
            f"ON {PT1_EQUILIBRIUM_TABLE}(key_hash)"
        )
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET artifact = NULL, payload_codec_version = ? "
            "WHERE key_hash = ?",
            (invalid_codec_stamp, invalid_hash),
        )
        rows_before = conn.execute(
            f"SELECT rowid, key_hash, artifact, payload_codec_version "
            f"FROM {PT1_EQUILIBRIUM_TABLE} ORDER BY rowid"
        ).fetchall()
    invalid_rowid = next(row[0] for row in rows_before if row[1] == invalid_hash)
    assert len(rows_before) == 2
    assert (invalid_hash, None, invalid_codec_stamp) in [
        row[1:] for row in rows_before
    ]
    sha_before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    for args in ((db_path,), (db_path, "--apply")):
        assert prune_reduced_real_cache_main([str(arg) for arg in args]) == 1
        output = capsys.readouterr()
        assert "PT-1 row artifact identity is invalid: None" in output.err
        assert f": {invalid_rowid}" in output.err
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(
                f"SELECT rowid, key_hash, artifact, payload_codec_version "
                f"FROM {PT1_EQUILIBRIUM_TABLE} ORDER BY rowid"
            ).fetchall() == rows_before
        assert hashlib.sha256(db_path.read_bytes()).hexdigest() == sha_before


def test_reduced_real_prune_refuses_newer_codec_without_changes(
    tmp_path: Path,
    capsys,
) -> None:
    db_path = tmp_path / "reduced-real-newer-codec.sqlite"
    freeze_hash = _put_cache_row(db_path, tag="stale-freeze")
    equilibrium_hash = _put_replayable_equilibrium_cache_row(
        db_path,
        tag="newer-equilibrium",
    )
    current_version = rrd._payload_codec_version("equilibrium_post_record")
    assert current_version is not None
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = NULL WHERE key_hash = ?",
            (freeze_hash,),
        )
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = ? WHERE key_hash = ?",
            (current_version + 1, equilibrium_hash),
        )

    with sqlite3.connect(db_path) as conn:
        rows_before = conn.execute(
            f"SELECT * FROM {PT1_EQUILIBRIUM_TABLE} ORDER BY key_hash"
        ).fetchall()
        assert conn.execute(
            f"SELECT value FROM {PT1_METADATA_TABLE} WHERE key = ?",
            ("store_schema_version",),
        ).fetchone()[0] == PT1_STORE_SCHEMA_VERSION

    for args in ((db_path,), (db_path, "--apply")):
        assert prune_reduced_real_cache_main([str(arg) for arg in args]) == 1
        output = capsys.readouterr()
        assert "newer than this checkout" in output.err
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(
                f"SELECT * FROM {PT1_EQUILIBRIUM_TABLE} ORDER BY key_hash"
            ).fetchall() == rows_before


def test_pt1_read_refuses_newer_codec_with_shared_error(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "reduced-real-read-newer-codec.sqlite"
    key_hash = _put_replayable_equilibrium_cache_row(db_path)
    artifact = "equilibrium_post_record"
    current_version = rrd._payload_codec_version(artifact)
    assert current_version is not None
    with sqlite3.connect(db_path) as conn:
        key_bytes = bytes(
            conn.execute(
                f"SELECT key_bytes FROM {PT1_EQUILIBRIUM_TABLE} "
                "WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()[0]
        )
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = ? WHERE key_hash = ?",
            (current_version + 1, key_hash),
        )
    with pytest.raises(rrd.PT1PersistentStoreCorrupt) as exc_info:
        PT1PersistentEquilibriumStore(db_path).get(
            artifact=artifact,
            key=json.loads(key_bytes),
            key_bytes=key_bytes,
            key_hash=key_hash,
        )
    assert str(exc_info.value) == (
        "PT-1 row payload codec stamp is newer than this checkout: "
        f"{current_version + 1} > {current_version}: {key_hash}"
    )


def test_reduced_real_prune_refuses_non_integer_codec_stamp_in_real_store(
    tmp_path: Path,
    capsys,
) -> None:
    db_path = tmp_path / "reduced-real-non-integer-codec-stamp.sqlite"
    key_hash = _put_replayable_equilibrium_cache_row(db_path)
    artifact = "equilibrium_post_record"
    current_version = rrd._payload_codec_version(artifact)
    assert current_version is not None
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = ? WHERE key_hash = ?",
            (current_version + 0.5, key_hash),
        )
        storage_type = conn.execute(
            f"SELECT typeof(payload_codec_version) "
            f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()[0]
    assert storage_type == "real"

    with sqlite3.connect(db_path) as conn:
        rows_before = conn.execute(
            f"SELECT * FROM {PT1_EQUILIBRIUM_TABLE} ORDER BY key_hash"
        ).fetchall()
    for args in ((db_path,), (db_path, "--apply")):
        assert prune_reduced_real_cache_main([str(arg) for arg in args]) == 1
        output = capsys.readouterr()
        assert "invalid storage types" in output.err
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(
                f"SELECT * FROM {PT1_EQUILIBRIUM_TABLE} ORDER BY key_hash"
            ).fetchall() == rows_before


def _put_internal_analytical_cache_row(db_path: Path) -> None:
    corpus_version = current_corpus_version()
    key = {
        "schema_version": SCHEMA_VERSION,
        "namespace_id": "alphamelts:equilibrium-composite",
        "artifact": "equilibrium_post_record",
        "code_version": "test",
        "corpus_version": corpus_version,
        "data_digests": {},
        "backend": {
            "backend_name": "internal-analytical",
            "backend_class": "InternalAnalyticalBackend",
            "corpus_version": corpus_version,
        },
        "provider": {
            "resolved_provider_id": "builtin-backend-equilibrium",
            "authoritative_provider_id": "builtin-backend-equilibrium",
            "fallback_provider_id": None,
        },
    }
    payload = {
        "authority": {
            "schema": "reduced-real-authority-v1",
            "evidence_class": "melts",
            "backend_family": "alphamelts",
            "backend": key["backend"],
            "provider": key["provider"],
            "vapor_pressure": {
                "resolved_provider_id": "builtin-vapor-pressure",
                "resolved_role": "authoritative",
            },
        },
        "equilibrium_result": {"status": "ok"},
    }
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    payload_hash = hashlib.sha256(payload_bytes).hexdigest()
    PT1PersistentEquilibriumStore(db_path)
    with sqlite3.connect(db_path) as con:
        con.execute(
            f"""
            INSERT INTO {PT1_EQUILIBRIUM_TABLE} (
                key_hash, artifact, store_schema_version,
                request_schema_version, key_sha256, payload_sha256,
                key_bytes, payload_bytes, code_version, corpus_version,
                engine_version, data_digests_json, created_at, git_dirty
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                key_hash,
                "equilibrium_post_record",
                PT1_STORE_SCHEMA_VERSION,
                SCHEMA_VERSION,
                key_hash,
                payload_hash,
                sqlite3.Binary(key_bytes),
                sqlite3.Binary(payload_bytes),
                "test",
                corpus_version,
                "test",
                "{}",
                "2026-07-12T00:00:00Z",
                0,
            ),
        )


def test_seed_cache_merges_sources_idempotently(tmp_path: Path) -> None:
    source = tmp_path / "source.db"
    target = tmp_path / "target.db"
    _put_cache_row(source, tag="a")

    first = seed_cache(target, [source])
    second = seed_cache(target, [source])

    assert first["inserted_rows"] == 1
    assert first["rows_after"] == 1
    assert second["inserted_rows"] == 0
    assert payload_count(target) == 1


@pytest.mark.parametrize(
    ("drop_codec_column", "expected_version"),
    [
        (False, rrd.PT0_GATE_CURVE_CODEC_VERSION),
        (True, None),
    ],
    ids=("current-stamp", "legacy-unmigrated"),
)
def test_seed_cache_preserves_or_carries_missing_payload_codec_version(
    tmp_path: Path,
    drop_codec_column: bool,
    expected_version: int | None,
) -> None:
    source = tmp_path / "codec-source.db"
    target = tmp_path / "codec-target.db"
    _put_cache_row(source, tag="codec-transfer")
    if drop_codec_column:
        with sqlite3.connect(source) as conn:
            conn.execute(
                f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
                "DROP COLUMN payload_codec_version"
            )

    seed_cache(target, [source])

    with sqlite3.connect(target) as conn:
        (stored_version,) = conn.execute(
            f"SELECT payload_codec_version FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert stored_version == expected_version


def test_seed_cache_refreshes_stale_stamp_for_identical_row(tmp_path: Path) -> None:
    source = tmp_path / "fresh-codec-source.db"
    target = tmp_path / "stale-codec-target.db"
    _put_cache_row(source, tag="codec-refresh")
    target.write_bytes(source.read_bytes())
    with sqlite3.connect(target) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = ?",
            (rrd.PT0_GATE_CURVE_CODEC_VERSION - 1,),
        )

    seed_cache(target, [source])

    with sqlite3.connect(target) as conn:
        (stored_version,) = conn.execute(
            f"SELECT payload_codec_version FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert stored_version == rrd.PT0_GATE_CURVE_CODEC_VERSION


def test_seed_cache_accepts_new_schema_equilibrium_authority(tmp_path: Path) -> None:
    source = tmp_path / "source-real.db"
    target = tmp_path / "target-real.db"
    _put_real_equilibrium_cache_row(source)

    result = seed_cache(target, [source])

    assert result["inserted_rows"] == 1
    assert payload_count(target) == 1


@pytest.mark.parametrize("transport", ["seed", "merge"])
@pytest.mark.parametrize(
    "repair_notices_json",
    ['[{"kind":"seed_repair"}]', "[]", None],
)
def test_seed_and_merge_preserve_repair_notice_values(
    tmp_path: Path,
    transport: str,
    repair_notices_json: str | None,
) -> None:
    source = tmp_path / f"{transport}-notice-source.db"
    target = tmp_path / f"{transport}-notice-target.db"
    _put_cache_row(source, tag=f"notice-{transport}")
    with sqlite3.connect(source) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET repair_notices_json = ?",
            (repair_notices_json,),
        )

    if transport == "seed":
        seed_cache(target, [source])
    else:
        assert merge_grind_cache.main([str(target), str(source)]) == 0

    with sqlite3.connect(target) as conn:
        (stored,) = conn.execute(
            f"SELECT repair_notices_json FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert stored == repair_notices_json


@pytest.mark.parametrize("transport", ["seed", "merge"])
def test_seed_and_merge_accept_v2_source_without_modifying_it(
    tmp_path: Path,
    transport: str,
) -> None:
    source = tmp_path / f"{transport}-legacy-v2-source.db"
    target = tmp_path / f"{transport}-legacy-v2-target.db"
    _put_cache_row(source, tag=f"legacy-v2-{transport}")
    with sqlite3.connect(source) as conn:
        key_hash, key_bytes, payload_bytes = conn.execute(
            f"SELECT key_hash, key_bytes, payload_bytes "
            f"FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET store_schema_version = ?",
            (PT1_LEGACY_STORE_SCHEMA_VERSION,),
        )
        conn.execute(
            f"UPDATE {PT1_METADATA_TABLE} SET value = ? "
            "WHERE key = 'store_schema_version'",
            (PT1_LEGACY_STORE_SCHEMA_VERSION,),
        )
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN repair_notices_json"
        )
    source_sha256 = hashlib.sha256(source.read_bytes()).hexdigest()

    if transport == "seed":
        result = seed_cache(target, [source])
        assert result["inserted_rows"] == 1
    else:
        assert merge_grind_cache.main([str(target), str(source)]) == 0

    with sqlite3.connect(target) as conn:
        stored = conn.execute(
            f"SELECT store_schema_version, key_bytes, payload_bytes, "
            f"repair_notices_json FROM {PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert stored == (PT1_STORE_SCHEMA_VERSION, key_bytes, payload_bytes, None)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_sha256


def test_reduced_real_prune_accepts_v2_codec_layout_without_repair_notices(
    tmp_path: Path,
    capsys,
) -> None:
    db_path = tmp_path / "prune-legacy-v2-without-repair-notices.sqlite"
    _put_cache_row(db_path, tag="prune-legacy-v2")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET store_schema_version = ?",
            (PT1_LEGACY_STORE_SCHEMA_VERSION,),
        )
        conn.execute(
            f"UPDATE {PT1_METADATA_TABLE} SET value = ? "
            "WHERE key = 'store_schema_version'",
            (PT1_LEGACY_STORE_SCHEMA_VERSION,),
        )
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN repair_notices_json"
        )
    source_sha256 = hashlib.sha256(db_path.read_bytes()).hexdigest()

    dry_run = _run_reduced_real_prune(capsys, db_path)

    assert dry_run["dry_run"] is True
    assert dry_run["rows_by_artifact"]["freeze_gate_curve"] == 1
    assert dry_run["matched_by_artifact"]["freeze_gate_curve"] == 0
    assert dry_run["deleted_by_artifact"]["freeze_gate_curve"] == 0
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == source_sha256


def test_seed_cache_ignores_source_only_columns_and_leaves_source_unchanged(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source-with-extra-column.db"
    target = tmp_path / "target-current-schema.db"
    _put_cache_row(source, tag="source-only-column")
    with sqlite3.connect(source) as conn:
        (key_hash,) = conn.execute(
            f"SELECT key_hash FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN source_only_metadata TEXT"
        )
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET source_only_metadata = 'ignored' WHERE key_hash = ?",
            (key_hash,),
        )
    source_sha256 = hashlib.sha256(source.read_bytes()).hexdigest()

    summary = seed_cache(target, [source])

    assert summary["inserted_rows"] == 1
    with sqlite3.connect(target) as conn:
        target_columns = {
            str(row[1])
            for row in conn.execute(f"PRAGMA table_info({PT1_EQUILIBRIUM_TABLE})")
        }
        assert "source_only_metadata" not in target_columns
        assert conn.execute(
            f"SELECT 1 FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone() == (1,)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_sha256


def test_seed_cache_refuses_cross_schema_source(tmp_path: Path) -> None:
    source = tmp_path / "source.db"
    target = tmp_path / "target.db"
    _put_cache_row(source, tag="cross-schema")
    with sqlite3.connect(source) as con:
        con.execute(
            f"UPDATE {PT1_METADATA_TABLE} SET value=? WHERE key=?",
            ("pt1-old-schema", "store_schema_version"),
        )

    with pytest.raises(CacheSourceSchemaMismatch) as exc_info:
        seed_cache(target, [source])

    message = str(exc_info.value)
    assert str(source) in message
    assert "pt1-old-schema" in message
    assert PT1_STORE_SCHEMA_VERSION in message
    assert payload_count(target) == 0


def test_validate_source_schema_does_not_create_missing_source(tmp_path: Path) -> None:
    source = tmp_path / "missing.db"

    with pytest.raises(FileNotFoundError):
        validate_source_schema(source)

    assert not source.exists()


def test_merge_grind_cache_refuses_row_schema_mismatch_before_target_create(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = tmp_path / "source.db"
    target = tmp_path / "target.db"
    _put_cache_row(source, tag="old-row-schema")
    with sqlite3.connect(source) as con:
        con.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET store_schema_version=?",
            ("pt1-old-row-schema",),
        )

    rc = merge_grind_cache.main([str(target), str(source)])
    captured = capsys.readouterr()

    assert rc == 2
    assert "pt1-old-row-schema" in captured.err
    assert PT1_STORE_SCHEMA_VERSION in captured.err
    assert not target.exists()


def test_merge_grind_cache_missing_source_does_not_create_files(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "missing.db"
    target = tmp_path / "target.db"

    rc = merge_grind_cache.main([str(target), str(missing)])
    captured = capsys.readouterr()

    assert rc == 2
    assert "cache source does not exist" in captured.err
    assert not missing.exists()
    assert not target.exists()


def test_merge_grind_cache_resumes_existing_partial_target(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "target.db"
    source_existing = tmp_path / "source-existing.db"
    source_new = tmp_path / "source-new.db"
    _put_cache_row(target, tag="already-merged")
    shutil.copyfile(target, source_existing)
    _put_cache_row(source_new, tag="remaining")

    rc = merge_grind_cache.main(
        [str(target), str(source_existing), str(source_new)]
    )
    captured = capsys.readouterr()

    assert rc == 0
    assert "inserted=0" in captured.out
    assert "inserted=1" in captured.out
    assert payload_count(target) == 2


def test_merge_grind_cache_refuses_invalid_later_source_before_target_create(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    valid = tmp_path / "valid.db"
    invalid = tmp_path / "invalid.db"
    target = tmp_path / "target.db"
    _put_cache_row(valid, tag="valid")
    _put_internal_analytical_cache_row(invalid)

    rc = merge_grind_cache.main([str(target), str(valid), str(invalid)])
    captured = capsys.readouterr()

    assert rc == 2
    assert "internal-analytical" in captured.err
    assert not target.exists()


def test_seed_cache_refuses_invalid_later_source_without_mutating_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target.db"
    valid = tmp_path / "valid.db"
    invalid = tmp_path / "invalid.db"
    _put_cache_row(target, tag="existing")
    _put_cache_row(valid, tag="valid")
    _put_internal_analytical_cache_row(invalid)
    before = target.read_bytes()

    with pytest.raises(RuntimeError, match="internal-analytical"):
        seed_cache(target, [valid, invalid])

    assert target.read_bytes() == before
    assert payload_count(target) == 1


@pytest.mark.parametrize("operation", ("seed", "merge"))
def test_seed_and_merge_reject_null_gate_payload_before_copy(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    operation: str,
) -> None:
    target = tmp_path / f"{operation}-target.db"
    source = tmp_path / f"{operation}-source.db"
    _put_cache_row(target, tag="existing")
    _put_cache_row(source, tag="incoming")
    _replace_gate_payload_with_null(source)
    before = target.read_bytes()

    if operation == "seed":
        with pytest.raises(CacheSourceRowInvalid, match="payload must be a mapping"):
            seed_cache(target, [source])
    else:
        rc = merge_grind_cache.main([str(target), str(source)])
        captured = capsys.readouterr()
        assert rc == 2
        assert "payload must be a mapping" in captured.err

    assert target.read_bytes() == before
    assert payload_count(target) == 1


@pytest.mark.parametrize("transport", ["seed", "merge"])
def test_seed_and_merge_reject_null_equilibrium_result_payload(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    transport: str,
) -> None:
    source = tmp_path / f"{transport}-null-equilibrium-source.db"
    target = tmp_path / f"{transport}-null-equilibrium-target.db"
    _put_equilibrium_result_cache_row(source)
    _put_cache_row(target, tag="existing")
    payload_bytes = canonical_json_bytes(None)
    with sqlite3.connect(source) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_bytes = ?, payload_sha256 = ?, payload_codec_version = ?",
            (
                sqlite3.Binary(payload_bytes),
                hashlib.sha256(payload_bytes).hexdigest(),
                rrd._payload_codec_version("equilibrium_result"),
            ),
        )
    before = target.read_bytes()

    if transport == "seed":
        with pytest.raises(CacheSourceRowInvalid, match="cache source payload"):
            seed_cache(target, [source])
    else:
        rc = merge_grind_cache.main([str(target), str(source)])
        captured = capsys.readouterr()
        assert rc == 2
        assert "cache source payload" in captured.err

    assert target.read_bytes() == before
    assert payload_count(target) == 1


def test_seed_cache_refuses_mixed_epoch_collision_without_mutating_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target.db"
    conflicting = tmp_path / "conflicting.db"
    _put_cache_row(target, tag="same-key")
    shutil.copyfile(target, conflicting)
    with sqlite3.connect(conflicting) as con:
        con.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET created_at=?",
            ("2026-07-12T01:02:03Z",),
        )
    before = target.read_bytes()

    with pytest.raises(CacheMergeCollision):
        seed_cache(target, [conflicting])

    assert target.read_bytes() == before


def test_seed_cache_refuses_late_source_hash_drift_without_mutating_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target.db"
    valid = tmp_path / "valid.db"
    invalid = tmp_path / "invalid.db"
    _put_cache_row(target, tag="existing")
    _put_cache_row(valid, tag="valid")
    _put_cache_row(invalid, tag="hash-drift")
    with sqlite3.connect(invalid) as con:
        con.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET payload_sha256=?",
            ("0" * 64,),
        )
    before = target.read_bytes()

    with pytest.raises(CacheSourceRowInvalid, match="payload_sha256"):
        seed_cache(target, [valid, invalid])

    assert target.read_bytes() == before


def test_seed_cache_refuses_malformed_late_source_metadata_without_mutating_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target.db"
    valid = tmp_path / "valid.db"
    invalid = tmp_path / "invalid.db"
    _put_cache_row(target, tag="existing")
    _put_cache_row(valid, tag="valid")
    _put_cache_row(invalid, tag="bad-metadata")
    with sqlite3.connect(invalid) as con:
        con.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET created_at=?, git_dirty=?",
            ("not-a-timestamp", "not-a-flag"),
        )
    before = target.read_bytes()

    with pytest.raises(CacheSourceRowInvalid, match="git_dirty"):
        seed_cache(target, [valid, invalid])

    assert target.read_bytes() == before


def test_seed_cache_refuses_late_source_artifact_key_drift_without_mutating_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target.db"
    valid = tmp_path / "valid.db"
    invalid = tmp_path / "invalid.db"
    _put_cache_row(target, tag="existing")
    _put_cache_row(valid, tag="valid")
    _put_cache_row(invalid, tag="artifact-drift")
    with sqlite3.connect(invalid) as con:
        con.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET artifact=?",
            ("wrong-artifact",),
        )
    before = target.read_bytes()

    with pytest.raises(CacheSourceRowInvalid, match="artifact"):
        seed_cache(target, [valid, invalid])

    assert target.read_bytes() == before


def test_analyze_dose_cache_study_extracts_dose_and_hour_profile(tmp_path: Path) -> None:
    study = tmp_path / "study"
    study.mkdir()
    records = [
        {
            "candidate_id": "a",
            "cache_hit": False,
            "cache_key": "shared",
            "patch": {
                "campaigns": {
                    "C3": {"alkali_dosing": {"Na_kg": 10.0, "K_kg": 2.0}}
                }
            },
            "trace_summary": {
                "per_hour": [
                    {"hour": 1, "reduced_real_cache_state": "cached_exact"},
                    {"hour": 2, "reduced_real_cache_state": "live_fill"},
                ],
                "reduced_real_cache": {
                    "cache_state_counts": {"cached_exact": 1, "live_fill": 1},
                    "misses": 0,
                },
            },
        },
        {
            "candidate_id": "b",
            "cache_hit": True,
            "cache_key": "shared",
            "patch": {
                "campaigns": {
                    "C3": {"alkali_dosing": {"Na_kg": 20.0, "K_kg": 2.0}}
                }
            },
            "trace_summary": {"per_hour": [{"hour": 1, "cache_state": "cached_exact"}]},
        },
    ]
    (study / "provenance.jsonl").write_text(
        "\n".join(json.dumps(record) for record in records) + "\n",
        encoding="utf-8",
    )

    summary = summarize(load_provenance(study))

    assert summary["dose_records"] == 2
    assert summary["dose_ranges"]["Na_kg"] == {
        "min": 10.0,
        "max": 20.0,
        "unique_count": 2,
    }
    assert summary["candidate_result_cache"]["hits"] == 1
    assert summary["candidate_result_cache"]["misses"] == 1
    assert summary["per_hour_profile_available"] is True
    assert summary["per_hour_cache_state_counts"]["1"]["cached_exact"] == 2
    assert summary["per_hour_cache_state_counts"]["2"]["live_fill"] == 1
    assert len(summary["dose_divergent_shared_evalspec_cache_keys"]) == 1


def test_cache_trace_payload_strips_full_trace_when_compact_profile_exists() -> None:
    run_execution = SimpleNamespace(
        per_hour=(
            {
                "hour": 1,
                "campaign": "C3",
                "T_C": 1320.0,
                "reduced_real_cache_state": "cached_exact",
                "full_run_payload": {"must": "not leak"},
            },
        ),
        reduced_real_cache={"cache_state_counts": {"cached_exact": 1}, "misses": 0},
        trace={
            "raw": "fallback",
            "per_hour": [{"full_run_payload": {"must": "not leak"}}],
        },
    )

    payload = _cache_trace_payload(run_execution, None)

    assert payload == {
        "reduced_real_cache": {"cache_state_counts": {"cached_exact": 1}, "misses": 0},
        "per_hour": [
            {
                "hour": 1,
                "campaign": "C3",
                "T_C": 1320.0,
                "reduced_real_cache_state": "cached_exact",
            }
        ],
    }
    assert "raw" not in payload


def test_cache_trace_payload_preserves_compact_reduced_real_profile() -> None:
    run_execution = SimpleNamespace(
        per_hour=(
            {
                "hour": 1,
                "campaign": "C3",
                "T_C": 1320.0,
                "reduced_real_cache_state": "cached_exact",
            },
            {
                "hour": 2,
                "campaign": "C3",
                "T_C": 1380.0,
                "reduced_real_cache_state": "live_fill",
            },
        ),
        reduced_real_cache={
            "cache_state_counts": {"cached_exact": 1, "live_fill": 1},
            "misses": 0,
        },
        trace={"raw": "fallback"},
    )

    payload = _cache_trace_payload(run_execution, {"composition_target": {"metric": "x"}})

    assert payload["composition_target"] == {"metric": "x"}
    assert payload["reduced_real_cache"]["cache_state_counts"]["live_fill"] == 1
    assert payload["per_hour"] == [
        {
            "hour": 1,
            "campaign": "C3",
            "T_C": 1320.0,
            "reduced_real_cache_state": "cached_exact",
        },
        {
            "hour": 2,
            "campaign": "C3",
            "T_C": 1380.0,
            "reduced_real_cache_state": "live_fill",
        },
    ]
