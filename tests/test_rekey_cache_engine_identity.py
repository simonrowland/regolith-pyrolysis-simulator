import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from simulator import corpus_version
from simulator import reduced_real_determinism as rrd
from scripts import rekey_cache_engine_identity as rekey
from tests.cache_rekey_fixtures import put_rekey_gate_row
from tests.pt1_index_oracle import independent_ladder_distance


@pytest.fixture
def target_corpus_version(monkeypatch) -> str:
    target = "target"
    monkeypatch.setattr(
        corpus_version,
        "interoperable_corpus_versions",
        lambda: (target,),
    )
    return target


def _write_rekeyable_rows(
    db_path: Path,
    engine_versions: tuple[str, ...] = ("one", "two"),
) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        f"""
        CREATE TABLE {rekey.PT1_EQUILIBRIUM_TABLE} (
            key_hash TEXT PRIMARY KEY,
            key_sha256 TEXT,
            key_bytes BLOB,
            engine_version TEXT,
            corpus_version TEXT
        )
        """
    )
    for engine_version in engine_versions:
        key_bytes = rekey.canonical_json_bytes(
            {
                "backend": {"backend_name": "alphamelts"},
                "engine_version": engine_version,
            }
        )
        key_hash = hashlib.sha256(key_bytes).hexdigest()
        conn.execute(
            f"INSERT INTO {rekey.PT1_EQUILIBRIUM_TABLE} VALUES (?, ?, ?, ?, ?)",
            (key_hash, key_hash, key_bytes, engine_version, None),
        )
    conn.commit()
    conn.close()


def test_legacy_key_only_admission_accepts_absent_artifact_column(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy-key-only.db"
    _write_rekeyable_rows(db_path, engine_versions=("one",))

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        table_columns = rekey._table_columns(conn)
        row, _current_codec = next(
            rekey._iter_rekey_rows(conn, table_columns=table_columns)
        )

    admitted = rrd._admit_stored_row(
        row,
        store_kind="pt1",
        scope="key",
        key_only=True,
        table_columns=table_columns,
    )

    assert admitted is not None
    assert admitted.entry["key"]["engine_version"] == "one"


@pytest.mark.parametrize("dry_run", (True, False), ids=("preview", "apply"))
def test_rekey_refuses_empty_bare_four_column_payload_layout(
    tmp_path: Path,
    target_corpus_version: str,
    dry_run: bool,
) -> None:
    db_path = tmp_path / "bare-four-column-empty.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"CREATE TABLE {rekey.PT1_EQUILIBRIUM_TABLE} ("
            "key_hash TEXT, artifact TEXT, key_bytes BLOB, payload_bytes BLOB)"
        )
    digest_before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="unrecognized equilibrium table layout",
    ):
        rekey.rekey_cache(
            db_path,
            target_corpus_version=target_corpus_version,
            dry_run=dry_run,
        )

    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == digest_before


def test_pre_rekey_key_only_layout_is_accepted_by_prune_and_rekey(
    tmp_path: Path,
    target_corpus_version: str,
) -> None:
    db_path = tmp_path / "legacy-pre-rekey-key-only.db"
    key_bytes = rekey.canonical_json_bytes(
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        }
    )
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"CREATE TABLE {rekey.PT1_EQUILIBRIUM_TABLE} ("
            "key_hash TEXT PRIMARY KEY, key_sha256 TEXT, key_bytes BLOB, "
            "engine_version TEXT)"
        )
        conn.execute(
            f"INSERT INTO {rekey.PT1_EQUILIBRIUM_TABLE} VALUES (?, ?, ?, ?)",
            (key_hash, key_hash, key_bytes, "one"),
        )

    preview = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
        dry_run=True,
    )
    assert preview.rows_before == 1
    prune_preview = rrd._prune_pt1_payload_codec_rows(db_path)
    assert sum(prune_preview["rows_by_artifact"].values()) == 0
    prune_applied = rrd._prune_pt1_payload_codec_rows(db_path, apply=True)
    assert prune_applied["vacuumed"]

    applied = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
    )
    assert applied.rows_before == 1
    assert applied.rows_updated == 1
    with sqlite3.connect(db_path) as conn:
        columns = {
            str(row[1])
            for row in conn.execute(
                f"PRAGMA table_info({rekey.PT1_EQUILIBRIUM_TABLE})"
            )
        }
        assert "corpus_version" in columns
        (stored_corpus_version,) = conn.execute(
            f"SELECT corpus_version FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert stored_corpus_version == target_corpus_version


def test_rekey_accepts_populated_v2_layout_without_repair_notices(
    tmp_path: Path,
    target_corpus_version: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "legacy-v2-without-repair-notices.sqlite"
    key_hash, _payload_bytes = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = ?",
            (rrd.PT1_LEGACY_STORE_SCHEMA_VERSION,),
        )
        conn.execute(
            f"UPDATE {rrd.PT1_METADATA_TABLE} "
            "SET value = ? WHERE key = 'store_schema_version'",
            (rrd.PT1_LEGACY_STORE_SCHEMA_VERSION,),
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN repair_notices_json"
        )

    validation_columns: list[set[str]] = []
    original_validate = rekey._validate_pt1_structural_integrity

    def record_validation_projection(row, *args, **kwargs):
        validation_columns.append(set(row.keys()))
        return original_validate(row, *args, **kwargs)

    monkeypatch.setattr(
        rekey,
        "_validate_pt1_structural_integrity",
        record_validation_projection,
    )
    digest_before_preview = hashlib.sha256(db_path.read_bytes()).hexdigest()
    preview = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
        dry_run=True,
    )
    assert preview.rows_before == 1
    assert preview.rows_updated == 0
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == digest_before_preview

    applied = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
    )
    assert applied.rows_before == 1
    assert applied.rows_updated == 1
    assert validation_columns
    assert all("git_dirty" in columns for columns in validation_columns)

    with sqlite3.connect(db_path) as conn:
        table_columns = rekey._table_columns(conn)
        (
            stored_key_hash,
            stored_corpus_version,
            store_schema_version,
        ) = conn.execute(
            f"SELECT key_hash, corpus_version, store_schema_version "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE} WHERE key_hash != ?",
            (key_hash,),
        ).fetchone()
    assert "repair_notices_json" not in table_columns
    assert stored_key_hash != key_hash
    assert stored_corpus_version == target_corpus_version
    assert store_schema_version == rrd.PT1_LEGACY_STORE_SCHEMA_VERSION


@pytest.mark.parametrize(
    "payload_columns",
    (
        ("payload_bytes",),
        ("payload_sha256",),
        ("payload_bytes", "payload_sha256"),
        ("PAYLOAD_BYTES",),
    ),
    ids=(
        "payload-bytes",
        "payload-sha256",
        "both-payload-columns",
        "uppercase-payload-bytes",
    ),
)
def test_payload_bearing_legacy_key_layout_without_artifact_is_refused(
    tmp_path: Path,
    target_corpus_version: str,
    monkeypatch: pytest.MonkeyPatch,
    payload_columns: tuple[str, ...],
) -> None:
    db_path = tmp_path / "payload-bearing-legacy-key-only.db"
    key_bytes = rekey.canonical_json_bytes(
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        }
    )
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    opaque_payload = b"opaque legacy payload"
    payload_types = {"payload_bytes": "BLOB", "payload_sha256": "TEXT"}
    columns = [
        "key_hash TEXT PRIMARY KEY",
        "key_sha256 TEXT",
        "key_bytes BLOB",
        "engine_version TEXT",
    ]
    columns.extend(
        f"{column} {payload_types[column.casefold()]}"
        for column in payload_columns
    )
    values: list[object] = [
        key_hash,
        key_hash,
        sqlite3.Binary(key_bytes),
        "one",
    ]
    for column in payload_columns:
        values.append(
            sqlite3.Binary(opaque_payload)
            if column.casefold() == "payload_bytes"
            else hashlib.sha256(opaque_payload).hexdigest()
        )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"CREATE TABLE {rekey.PT1_EQUILIBRIUM_TABLE} ({', '.join(columns)})"
        )
        placeholders = ", ".join("?" for _ in values)
        conn.execute(
            f"INSERT INTO {rekey.PT1_EQUILIBRIUM_TABLE} VALUES ({placeholders})",
            tuple(values),
        )

    digest_before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    vacuum_calls: list[sqlite3.Connection] = []
    monkeypatch.setattr(
        rrd,
        "_vacuum_pt1_cache",
        lambda connection: vacuum_calls.append(connection),
    )
    expected_error = (
        "non-canonical column spelling"
        if any(column != column.casefold() for column in payload_columns)
        else "unrecognized equilibrium table layout"
    )
    for dry_run in (True, False):
        with pytest.raises(
            rrd.PT1PersistentStoreCorrupt,
            match=expected_error,
        ):
            rekey.rekey_cache(
                db_path,
                target_corpus_version=target_corpus_version,
                dry_run=dry_run,
            )
        assert hashlib.sha256(db_path.read_bytes()).hexdigest() == digest_before
    for apply in (False, True):
        with pytest.raises(
            rrd.PT1PersistentStoreCorrupt,
            match=expected_error,
        ):
            rrd._prune_pt1_payload_codec_rows(db_path, apply=apply)
        assert hashlib.sha256(db_path.read_bytes()).hexdigest() == digest_before
    assert vacuum_calls == []
    assert not list(tmp_path.glob(f"{db_path.name}.backup-*"))


def test_noncanonical_current_layout_is_refused_by_rekey_and_prune(
    tmp_path: Path,
    target_corpus_version: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "current-layout-noncanonical-column.db"
    put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "RENAME COLUMN key_hash TO KEY_HASH"
        )
        columns = {
            str(row[1])
            for row in conn.execute(
                f"PRAGMA table_info({rekey.PT1_EQUILIBRIUM_TABLE})"
            )
        }
    assert "KEY_HASH" in columns

    digest_before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    vacuum_calls: list[sqlite3.Connection] = []
    monkeypatch.setattr(
        rrd,
        "_vacuum_pt1_cache",
        lambda connection: vacuum_calls.append(connection),
    )
    for dry_run in (True, False):
        with pytest.raises(
            rrd.PT1PersistentStoreCorrupt,
            match="non-canonical column spelling",
        ):
            rekey.rekey_cache(
                db_path,
                target_corpus_version=target_corpus_version,
                dry_run=dry_run,
            )
        assert hashlib.sha256(db_path.read_bytes()).hexdigest() == digest_before
    for apply in (False, True):
        with pytest.raises(
            rrd.PT1PersistentStoreCorrupt,
            match="non-canonical column spelling",
        ):
            rrd._prune_pt1_payload_codec_rows(db_path, apply=apply)
        assert hashlib.sha256(db_path.read_bytes()).hexdigest() == digest_before

    assert vacuum_calls == []
    assert not list(tmp_path.glob(f"{db_path.name}.backup-*"))


def test_rekey_apply_refuses_generated_codec_column_before_backup(
    tmp_path: Path,
    target_corpus_version: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "generated-codec-rekey.sqlite"
    put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    codec_version = rrd._payload_codec_version("freeze_gate_curve")
    assert codec_version is not None
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN payload_codec_version"
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN payload_codec_version INTEGER "
            f"GENERATED ALWAYS AS ({codec_version}) VIRTUAL"
        )

    digest_before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    backup_calls: list[Path] = []
    monkeypatch.setattr(
        rekey,
        "_backup_db",
        lambda _conn, path: backup_calls.append(path),
    )
    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="hidden or generated column",
    ):
        rekey.rekey_cache(
            db_path,
            target_corpus_version=target_corpus_version,
        )

    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == digest_before
    assert backup_calls == []
    assert not list(tmp_path.glob(f"{db_path.name}.backup-*"))


def test_rekey_scans_past_first_batch_for_corrupt_schema_stamp(
    tmp_path: Path,
    target_corpus_version: str,
) -> None:
    db_path = tmp_path / "rekey-late-corrupt-stamp.db"
    engine_versions = tuple(f"version-{index:04d}" for index in range(901))
    _write_rekeyable_rows(db_path, engine_versions)
    payload_bytes = b"opaque legacy payload"
    payload_sha256 = hashlib.sha256(payload_bytes).hexdigest()
    legacy_columns = (
        ("artifact", "TEXT"),
        ("store_schema_version", "TEXT"),
        ("request_schema_version", "TEXT"),
        ("payload_sha256", "TEXT"),
        ("payload_bytes", "BLOB"),
        ("code_version", "TEXT"),
        ("data_digests_json", "TEXT"),
        ("created_at", "TEXT"),
        ("git_dirty", "INTEGER"),
    )
    with sqlite3.connect(db_path) as conn:
        for column, declaration in legacy_columns:
            conn.execute(
                f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
                f"ADD COLUMN {column} {declaration}"
            )
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} SET "
            "artifact = ?, store_schema_version = 'pt1', "
            "request_schema_version = 'legacy', payload_sha256 = ?, "
            "payload_bytes = ?, code_version = 'legacy', "
            "data_digests_json = '{}', "
            "created_at = '2020-01-01T00:00:00+00:00', git_dirty = 0",
            (
                "equilibrium_post_record",
                payload_sha256,
                sqlite3.Binary(payload_bytes),
            ),
        )

    preview = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
        dry_run=True,
    )
    assert preview.rows_before == 901
    assert preview.rows_updated == 0

    with sqlite3.connect(db_path) as conn:
        rowid, maximum_rowid = conn.execute(
            f"SELECT (SELECT rowid FROM {rekey.PT1_EQUILIBRIUM_TABLE} "
            "WHERE engine_version = ?), "
            f"MAX(rowid) FROM {rekey.PT1_EQUILIBRIUM_TABLE}",
            (engine_versions[-1],),
        ).fetchone()
        assert rowid == maximum_rowid
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = 'unsupported' "
            "WHERE engine_version = ?",
            (engine_versions[-1],),
        )
    digest_before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    for dry_run in (True, False):
        with pytest.raises(
            rrd.PT1PersistentStoreCorrupt,
            match="store schema version drift",
        ):
            rekey.rekey_cache(
                db_path,
                target_corpus_version=target_corpus_version,
                dry_run=dry_run,
            )
        assert hashlib.sha256(db_path.read_bytes()).hexdigest() == digest_before

    assert not list(tmp_path.glob("rekey-late-corrupt-stamp.db.backup-*"))


def test_prune_and_rekey_refuse_unrecognized_layout_with_artifact_dropped(
    tmp_path: Path,
    target_corpus_version: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "current-layout-without-artifact.db"
    key_hash, _payload_bytes = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = -1 WHERE key_hash = ?",
            (key_hash,),
        )
        columns = tuple(
            str(info[1])
            for info in conn.execute(
                f"PRAGMA table_info({rekey.PT1_EQUILIBRIUM_TABLE})"
            )
            if info[1] != "artifact"
        )
        projection = ", ".join(f'"{column}"' for column in columns)
        conn.execute(
            f"CREATE TABLE {rekey.PT1_EQUILIBRIUM_TABLE}_damaged AS "
            f"SELECT {projection} FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        )
        conn.execute(f"DROP TABLE {rekey.PT1_EQUILIBRIUM_TABLE}")
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE}_damaged "
            f"RENAME TO {rekey.PT1_EQUILIBRIUM_TABLE}"
        )
        row_before = conn.execute(
            f"SELECT key_hash, payload_codec_version, key_bytes "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchall()
    digest_before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    vacuum_calls: list[sqlite3.Connection] = []
    monkeypatch.setattr(
        rrd,
        "_vacuum_pt1_cache",
        lambda connection: vacuum_calls.append(connection),
    )

    for apply in (False, True):
        with pytest.raises(rrd.PT1PersistentStoreCorrupt, match="unrecognized"):
            rrd._prune_pt1_payload_codec_rows(db_path, apply=apply)
        assert hashlib.sha256(db_path.read_bytes()).hexdigest() == digest_before
        assert vacuum_calls == []

    for dry_run in (True, False):
        with pytest.raises(rrd.PT1PersistentStoreCorrupt, match="unrecognized"):
            rekey.rekey_cache(
                db_path,
                target_corpus_version=target_corpus_version,
                dry_run=dry_run,
            )
        assert hashlib.sha256(db_path.read_bytes()).hexdigest() == digest_before

    assert not list(tmp_path.glob("current-layout-without-artifact.db.backup-*"))
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            f"SELECT key_hash, payload_codec_version, key_bytes "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchall() == row_before


def test_rekey_and_shared_admission_report_same_first_structural_error(
    tmp_path: Path,
    target_corpus_version: str,
) -> None:
    db_path = tmp_path / "same-structural-error.db"
    key_hash, _payload_bytes = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = ?, key_sha256 = ? "
            "WHERE key_hash = ?",
            ("pt1-unsupported", "bad-checksum", key_hash),
        )
        table_columns = rekey._table_columns(conn)
        row = conn.execute(
            f"SELECT * FROM {rekey.PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert row is not None

    with pytest.raises(rrd.PT1PersistentStoreCorrupt) as admission_error:
        rrd._admit_stored_row(
            row,
            store_kind="pt1",
            scope="key",
            validate_store_schema_version=True,
            key_only=True,
            table_columns=table_columns,
        )
    with pytest.raises(rrd.PT1PersistentStoreCorrupt) as rekey_error:
        rekey.rekey_cache(
            db_path,
            target_corpus_version=target_corpus_version,
            dry_run=True,
        )

    assert str(rekey_error.value) == str(admission_error.value)


def test_failed_rekey_retry_reuses_content_addressed_backup(
    tmp_path: Path,
    target_corpus_version: str,
) -> None:
    db_path = tmp_path / "cache.db"
    _write_rekeyable_rows(db_path)

    for _attempt in range(2):
        with pytest.raises(sqlite3.IntegrityError):
            rekey.rekey_cache(
                db_path,
                target_corpus_version=target_corpus_version,
            )
        assert len(list(tmp_path.glob("cache.db.backup-*"))) == 1

    conn = sqlite3.connect(db_path)
    try:
        unchanged = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM {rekey.PT1_EQUILIBRIUM_TABLE}
            WHERE corpus_version IS NULL
            """
        ).fetchone()[0]
    finally:
        conn.close()
    assert unchanged == 2


def test_rekey_locks_identity_decision_before_backup(
    tmp_path: Path,
    monkeypatch,
    target_corpus_version: str,
) -> None:
    db_path = tmp_path / "cache.db"
    _write_rekeyable_rows(db_path, ("one",))
    original_backup = rekey._backup_db
    race_outcomes: list[str] = []

    def backup_with_racing_identity_update(
        conn: sqlite3.Connection,
        path: Path,
    ) -> tuple[Path, int]:
        raced_key_bytes = rekey.canonical_json_bytes(
            {
                "backend": {
                    "backend_name": "alphamelts",
                    "corpus_version": target_corpus_version,
                },
                "corpus_version": target_corpus_version,
            }
        )
        raced_key_hash = hashlib.sha256(raced_key_bytes).hexdigest()
        racer = sqlite3.connect(path, timeout=0.0)
        try:
            racer.execute(
                f"""
                UPDATE {rekey.PT1_EQUILIBRIUM_TABLE}
                SET key_hash = ?, key_sha256 = ?, key_bytes = ?,
                    engine_version = NULL, corpus_version = ?
                """,
                (
                    raced_key_hash,
                    raced_key_hash,
                    raced_key_bytes,
                    target_corpus_version,
                ),
            )
            racer.commit()
        except sqlite3.OperationalError as exc:
            assert "locked" in str(exc).lower()
            race_outcomes.append("locked")
        else:
            race_outcomes.append("committed")
        finally:
            racer.close()
        return original_backup(conn, path)

    monkeypatch.setattr(rekey, "_backup_db", backup_with_racing_identity_update)

    result = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
    )

    assert race_outcomes == ["locked"]
    assert result.rows_before == 1
    assert result.rows_updated == 1
    assert result.backup_path is not None
    with sqlite3.connect(result.backup_path) as backup_conn:
        (backup_key_bytes,) = backup_conn.execute(
            f"SELECT key_bytes FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert rekey._json_loads(bytes(backup_key_bytes))["engine_version"] == "one"


def test_rekey_deep_stored_key_is_typed_corruption(
    tmp_path: Path,
    target_corpus_version: str,
) -> None:
    db_path = tmp_path / "deep-key-cache.db"
    original_hash, _payload_bytes = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        (key_bytes,) = conn.execute(
            f"SELECT key_bytes FROM {rekey.PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (original_hash,),
        ).fetchone()
        deeply_nested_key = (
            bytes(key_bytes)[:-1]
            + b',"unread":'
            + b"[" * 1100
            + b"0"
            + b"]" * 1100
            + b"}"
        )
        new_hash = hashlib.sha256(deeply_nested_key).hexdigest()
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET key_hash = ?, key_sha256 = ?, key_bytes = ? "
            "WHERE key_hash = ?",
            (
                new_hash,
                new_hash,
                sqlite3.Binary(deeply_nested_key),
                original_hash,
            ),
        )

    with pytest.raises(rrd.PT1PersistentStoreCorrupt):
        rekey.rekey_cache(
            db_path,
            target_corpus_version=target_corpus_version,
            dry_run=True,
        )


def test_rekey_current_layout_admits_full_row_for_count_and_write(
    tmp_path: Path,
    target_corpus_version: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "current-layout-rekey-admission.db"
    put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    admission_rows: list[tuple[set[str], dict[str, object]]] = []
    original_admission = rekey._admit_stored_row

    def record_admission(row: object, **kwargs: object) -> object:
        admission_rows.append((set(row.keys()), dict(kwargs)))  # type: ignore[attr-defined]
        return original_admission(row, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(rekey, "_admit_stored_row", record_admission)
    result = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
    )

    assert result.rows_before == 1
    assert result.rows_updated == 1
    assert len(admission_rows) == 2
    for columns, kwargs in admission_rows:
        assert {"payload_bytes", "payload_sha256"} <= columns
        assert kwargs["store_kind"] == "pt1"
        assert kwargs["validate_store_schema_version"] is True
        assert kwargs["validate_interpolation_domain"] is True


def test_pt1_named_layout_fixtures_keep_exact_classifier_names(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "named-layout-classifier.db"
    put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        complete_current_columns = {
            str(row[1])
            for row in conn.execute(
                f"PRAGMA table_info({rekey.PT1_EQUILIBRIUM_TABLE})"
            )
        }
    assert rrd._pt1_classify_table_layout(complete_current_columns) == "current"

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"DROP INDEX IF EXISTS idx_{rekey.PT1_EQUILIBRIUM_TABLE}_h40"
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN physics_bucket_h40_distance"
        )
        current_without_optional_h40_columns = {
            str(row[1])
            for row in conn.execute(
                f"PRAGMA table_info({rekey.PT1_EQUILIBRIUM_TABLE})"
            )
        }
    assert (
        rrd._pt1_classify_table_layout(current_without_optional_h40_columns)
        == "current"
    )

    missing_git_dirty_db = tmp_path / "codec-layout-missing-git-dirty.db"
    put_rekey_gate_row(
        missing_git_dirty_db,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(missing_git_dirty_db) as conn:
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} DROP COLUMN git_dirty"
        )
        missing_git_dirty_columns = {
            str(row[1])
            for row in conn.execute(
                f"PRAGMA table_info({rekey.PT1_EQUILIBRIUM_TABLE})"
            )
        }
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = 'pt1', payload_codec_version = NULL"
        )
        payload_only_layout = rrd._pt1_classify_table_layout(
            missing_git_dirty_columns
        )
        codec_version = rrd._payload_codec_version("freeze_gate_curve")
        assert codec_version is not None
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = ?, payload_codec_version = ?",
            (
                rrd.PT1_STORE_SCHEMA_VERSION,
                codec_version,
            ),
        )
        codec_stamped_layout = rrd._pt1_classify_table_layout(
            missing_git_dirty_columns
        )
    assert payload_only_layout == "legacy_rekey_precodec_without_git_dirty"
    assert codec_stamped_layout == "legacy_rekey_precodec_without_git_dirty"

    optional_index_columns = frozenset(rrd._pt1_physics_index_column_names())
    layout_entries = tuple(rrd._PT1_NAMED_TABLE_LAYOUTS.items())
    for layout_name, columns in rrd._PT1_NAMED_TABLE_LAYOUTS.items():
        assert not (optional_index_columns & columns)
        assert rrd._pt1_classify_table_layout(columns) == layout_name
        if layout_name != "current":
            without_h40 = columns - {"physics_bucket_h40_distance"}
            assert rrd._pt1_classify_table_layout(without_h40) == layout_name

    for index, (left_name, left_columns) in enumerate(layout_entries):
        for right_name, right_columns in layout_entries[index + 1 :]:
            if len(left_columns) != len(right_columns):
                continue
            combined_columns = left_columns | right_columns
            matches = [
                (name, required_columns)
                for name, required_columns in layout_entries
                if required_columns <= combined_columns
                and not (
                    rrd._PT1_NAMED_TABLE_LAYOUT_FORBIDDEN_COLUMNS.get(
                        name,
                        frozenset(),
                    )
                    & combined_columns
                )
            ]
            assert matches
            same_size_matches = [
                name
                for name, required in matches
                if len(required) == len(left_columns)
            ]
            assert len(same_size_matches) <= 1, (
                f"equal-size layout match for {left_name} and {right_name}: "
                f"{same_size_matches}"
            )
            best_size = max(len(required) for _, required in matches)
            best_matches = [
                name for name, required in matches if len(required) == best_size
            ]
            assert len(best_matches) == 1, (
                f"ambiguous equal-size layouts for {left_name} and "
                f"{right_name}: {best_matches}"
            )


def test_rekey_and_prune_accept_current_layout_missing_optional_h40_distance(
    tmp_path: Path,
    target_corpus_version: str,
) -> None:
    db_path = tmp_path / "current-layout-without-optional-h40-distance.db"
    key_hash, _payload_bytes = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"DROP INDEX IF EXISTS idx_{rekey.PT1_EQUILIBRIUM_TABLE}_h40"
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN physics_bucket_h40_distance"
        )

    rekey_result = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
    )
    assert rekey_result.rows_before == 1
    assert rekey_result.rows_updated == 1
    with sqlite3.connect(db_path) as conn:
        stored_hash, stored_sha, stored_key_bytes, stored_corpus = conn.execute(
            f"SELECT key_hash, key_sha256, key_bytes, corpus_version "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
        columns = {
            str(row[1])
            for row in conn.execute(
                f"PRAGMA table_info({rekey.PT1_EQUILIBRIUM_TABLE})"
            )
        }
    assert stored_hash != key_hash
    assert stored_sha == stored_hash
    assert hashlib.sha256(bytes(stored_key_bytes)).hexdigest() == stored_hash
    assert stored_corpus == target_corpus_version
    assert "physics_bucket_h40_distance" not in columns

    prune_result = rrd._prune_pt1_payload_codec_rows(db_path, apply=True)
    assert prune_result["rows_by_artifact"]["freeze_gate_curve"] == 1
    assert prune_result["matched_by_artifact"]["freeze_gate_curve"] == 0
    assert prune_result["deleted_by_artifact"]["freeze_gate_curve"] == 0
    assert prune_result["vacuumed"]


def test_prune_alone_accepts_current_layout_missing_optional_h40_distance(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "prune-current-layout-without-optional-h40-distance.db"
    put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"DROP INDEX IF EXISTS idx_{rekey.PT1_EQUILIBRIUM_TABLE}_h40"
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN physics_bucket_h40_distance"
        )

    prune_result = rrd._prune_pt1_payload_codec_rows(db_path, apply=True)
    assert prune_result["rows_by_artifact"]["freeze_gate_curve"] == 1
    assert prune_result["matched_by_artifact"]["freeze_gate_curve"] == 0
    assert prune_result["deleted_by_artifact"]["freeze_gate_curve"] == 0
    assert prune_result["vacuumed"]


def test_prune_deletes_stale_row_by_key_hash_when_rowid_is_shadowed(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "prune-declared-rowid.db"
    stale_key_hash, _ = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
            "prune_case": "stale",
        },
        engine_version="one",
    )
    current_key_hash, _ = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
            "prune_case": "current",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        shadowed_rowid_table = (
            f"{rekey.PT1_EQUILIBRIUM_TABLE}_shadowed_rowid"
        )
        conn.execute(
            f"CREATE TABLE {shadowed_rowid_table} AS "
            f"SELECT *, 17 AS rowid FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        )
        conn.execute(
            f"CREATE UNIQUE INDEX {shadowed_rowid_table}_key_hash "
            f"ON {shadowed_rowid_table}(key_hash)"
        )
        conn.execute(f"DROP TABLE {rekey.PT1_EQUILIBRIUM_TABLE}")
        conn.execute(
            f"ALTER TABLE {shadowed_rowid_table} "
            f"RENAME TO {rekey.PT1_EQUILIBRIUM_TABLE}"
        )
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = NULL WHERE key_hash = ?",
            (stale_key_hash,),
        )

    result = rrd._prune_pt1_payload_codec_rows(db_path, apply=True)

    assert result["rows_by_artifact"]["freeze_gate_curve"] == 2
    assert result["matched_by_artifact"]["freeze_gate_curve"] == 1
    assert result["deleted_by_artifact"]["freeze_gate_curve"] == 1
    assert result["vacuumed"]
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            f"SELECT key_hash, rowid, payload_codec_version "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchall()
    assert rows == [
        (current_key_hash, 17, 3)
    ]


def test_prune_uses_binary_key_equality_for_nocase_column(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "prune-nocase-key-hash.db"
    stale_key_hash, _ = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
            "prune_case": "stale",
        },
        engine_version="one",
    )
    current_key_hash, _ = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
            "prune_case": "current",
        },
        engine_version="one",
    )
    table = rekey.PT1_EQUILIBRIUM_TABLE
    nocase_table = f"{table}_nocase"
    with sqlite3.connect(db_path) as conn:
        table_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()[0]
        nocase_sql = table_sql.replace(
            f"CREATE TABLE {table}", f"CREATE TABLE {nocase_table}", 1
        ).replace("key_hash TEXT PRIMARY KEY", "key_hash TEXT COLLATE NOCASE", 1)
        assert "key_hash TEXT COLLATE NOCASE" in nocase_sql
        conn.execute(nocase_sql)
        conn.execute(f"INSERT INTO {nocase_table} SELECT * FROM {table}")
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {nocase_table} RENAME TO {table}")
        conn.execute(
            f"CREATE UNIQUE INDEX prune_binary_key_hash "
            f"ON {table}(key_hash COLLATE BINARY)"
        )
        stale_binary_key = "A" * 64
        current_binary_key = "a" * 64
        conn.execute(
            f"UPDATE {table} SET key_hash=?, payload_codec_version=NULL "
            "WHERE key_hash=?",
            (stale_binary_key, stale_key_hash),
        )
        conn.execute(
            f"UPDATE {table} SET key_hash=?, payload_codec_version=3 "
            "WHERE key_hash=?",
            (current_binary_key, current_key_hash),
        )

    result = rrd._prune_pt1_payload_codec_rows(db_path, apply=True)

    assert result["matched_by_artifact"]["freeze_gate_curve"] == 1
    assert result["deleted_by_artifact"]["freeze_gate_curve"] == 1
    assert result["vacuumed"]
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            f"SELECT key_hash, payload_codec_version FROM {table}"
        ).fetchall()
    assert rows == [(current_binary_key, 3)]


def test_prune_refuses_null_key_hash_before_deleting_rows(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "prune-null-key-hash.db"
    key_hash, _ = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    table = rekey.PT1_EQUILIBRIUM_TABLE
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {table} SET key_hash=NULL, payload_codec_version=NULL "
            "WHERE key_hash=?",
            (key_hash,),
        )
        before_rows = conn.execute(f"SELECT * FROM {table}").fetchall()

    for apply in (False, True):
        with pytest.raises(
            rrd.PT1PersistentStoreCorrupt,
            match="NULL key_hash",
        ):
            rrd._prune_pt1_payload_codec_rows(db_path, apply=apply)
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(f"SELECT * FROM {table}").fetchall() == before_rows


@pytest.mark.parametrize("apply", (False, True), ids=("preview", "apply"))
def test_prune_refuses_row_schema_version_mismatch_with_metadata(
    tmp_path: Path,
    apply: bool,
) -> None:
    db_path = tmp_path / "prune-schema-version-mismatch.db"
    key_hash, _payload_bytes = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = ? WHERE key_hash = ?",
            (rrd.PT1_LEGACY_STORE_SCHEMA_VERSION, key_hash),
        )
    digest_before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="store schema version disagrees with metadata",
    ):
        rrd._prune_pt1_payload_codec_rows(db_path, apply=apply)

    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == digest_before


def test_prune_rolls_back_when_delete_count_differs_from_matches(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "prune-delete-count-mismatch.db"
    key_hash, _ = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    table = rekey.PT1_EQUILIBRIUM_TABLE
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {table} SET payload_codec_version=NULL WHERE key_hash=?",
            (key_hash,),
        )
        conn.execute("CREATE TABLE prune_audit (key_hash TEXT)")
        conn.execute(
            f"CREATE TRIGGER ignore_stale_prune BEFORE DELETE ON {table} "
            "WHEN OLD.payload_codec_version IS NULL BEGIN "
            "INSERT INTO prune_audit VALUES (OLD.key_hash); "
            "SELECT RAISE(IGNORE); END"
        )
        before_rows = conn.execute(f"SELECT * FROM {table}").fetchall()

    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="delete count mismatch.*matched=1, deleted=0",
    ):
        rrd._prune_pt1_payload_codec_rows(db_path, apply=True)

    with sqlite3.connect(db_path) as conn:
        assert conn.execute(f"SELECT * FROM {table}").fetchall() == before_rows
        assert conn.execute("SELECT * FROM prune_audit").fetchall() == []


def test_prune_requires_key_hash_to_be_primary_or_unique(tmp_path: Path) -> None:
    db_path = tmp_path / "prune-key-hash-not-unique.db"
    put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"CREATE TABLE {rekey.PT1_EQUILIBRIUM_TABLE}_without_key "
            f"AS SELECT * FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        )
        conn.execute(f"DROP TABLE {rekey.PT1_EQUILIBRIUM_TABLE}")
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE}_without_key "
            f"RENAME TO {rekey.PT1_EQUILIBRIUM_TABLE}"
        )
    digest_before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="key_hash is not a primary key or unique",
    ):
        rrd._prune_pt1_payload_codec_rows(db_path, apply=True)

    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == digest_before


def test_rekey_and_prune_accept_legacy_layout_missing_git_dirty_and_h40(
    tmp_path: Path,
    target_corpus_version: str,
) -> None:
    db_path = tmp_path / "legacy-layout-without-git-dirty-and-h40.db"
    key_hash, payload_bytes = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = ?, payload_codec_version = NULL "
            "WHERE key_hash = ?",
            (rrd.PT1_LEGACY_STORE_SCHEMA_VERSION, key_hash),
        )
        conn.execute(
            f"UPDATE {rrd.PT1_METADATA_TABLE} "
            "SET value = ? WHERE key = 'store_schema_version'",
            (rrd.PT1_LEGACY_STORE_SCHEMA_VERSION,),
        )
        conn.execute(
            f"DROP INDEX IF EXISTS idx_{rekey.PT1_EQUILIBRIUM_TABLE}_h40"
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN physics_bucket_h40_distance"
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN git_dirty"
        )
        columns = {
            str(row[1])
            for row in conn.execute(
                f"PRAGMA table_info({rekey.PT1_EQUILIBRIUM_TABLE})"
            )
        }

    assert rrd._pt1_classify_table_layout(columns) == (
        "legacy_rekey_precodec_without_git_dirty"
    )
    rekey_projection = rekey._rekey_row_projection(
        columns,
        current_codec=False,
    )
    with sqlite3.connect(db_path) as conn:
        projection_columns = {
            str(description[0])
            for description in conn.execute(
                f"SELECT {rekey_projection} "
                f"FROM {rekey.PT1_EQUILIBRIUM_TABLE} LIMIT 0"
            ).description
        }
    assert projection_columns == {
        "key_hash",
        "artifact",
        "store_schema_version",
        "key_sha256",
        "key_bytes",
        "payload_codec_version",
        "engine_version",
        "payload_bytes",
        "payload_sha256",
        "repair_notices_json",
        "law_disclosures_json",
        "_law_disclosures_json_sqlite_type",
    }

    rekey_result = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
    )
    assert rekey_result.rows_before == 1
    assert rekey_result.rows_updated == 1
    with sqlite3.connect(db_path) as conn:
        stored_hash, stored_sha, stored_key_bytes, stored_corpus, stored_payload = (
            conn.execute(
                f"SELECT key_hash, key_sha256, key_bytes, corpus_version, "
                f"payload_bytes FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
            ).fetchone()
        )
        columns_after_rekey = {
            str(row[1])
            for row in conn.execute(
                f"PRAGMA table_info({rekey.PT1_EQUILIBRIUM_TABLE})"
            )
        }
    assert stored_hash != key_hash
    assert stored_sha == stored_hash
    assert hashlib.sha256(bytes(stored_key_bytes)).hexdigest() == stored_hash
    assert stored_corpus == target_corpus_version
    assert stored_payload == payload_bytes
    assert "git_dirty" not in columns_after_rekey
    assert "physics_bucket_h40_distance" not in columns_after_rekey

    prune_preview = rrd._prune_pt1_payload_codec_rows(db_path)
    assert prune_preview["rows_by_artifact"]["freeze_gate_curve"] == 1
    assert prune_preview["matched_by_artifact"]["freeze_gate_curve"] == 1
    assert prune_preview["deleted_by_artifact"]["freeze_gate_curve"] == 0
    with sqlite3.connect(db_path) as conn:
        (rows_after_preview,) = conn.execute(
            f"SELECT count(*) FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert rows_after_preview == 1

    prune_result = rrd._prune_pt1_payload_codec_rows(db_path, apply=True)
    assert prune_result["rows_by_artifact"]["freeze_gate_curve"] == 1
    assert prune_result["matched_by_artifact"]["freeze_gate_curve"] == 1
    assert prune_result["deleted_by_artifact"]["freeze_gate_curve"] == 1
    assert prune_result["vacuumed"]
    with sqlite3.connect(db_path) as conn:
        (rows_after_apply,) = conn.execute(
            f"SELECT count(*) FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert rows_after_apply == 0


@pytest.mark.parametrize(
    ("operation", "apply"),
    (
        ("rekey", False),
        ("rekey", True),
        ("prune", False),
        ("prune", True),
    ),
    ids=("rekey-preview", "rekey-apply", "prune-preview", "prune-apply"),
)
def test_rekey_and_prune_refuse_current_layout_missing_required_column(
    tmp_path: Path,
    target_corpus_version: str,
    operation: str,
    apply: bool,
) -> None:
    db_path = tmp_path / f"current-layout-missing-required-{operation}-{apply}.db"
    put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN payload_sha256"
        )
    digest_before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    with pytest.raises(rrd.PT1PersistentStoreCorrupt):
        if operation == "rekey":
            rekey.rekey_cache(
                db_path,
                target_corpus_version=target_corpus_version,
                dry_run=not apply,
            )
        else:
            rrd._prune_pt1_payload_codec_rows(db_path, apply=apply)

    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == digest_before


def test_rekey_chooses_projection_from_each_row_codec_stamp(
    tmp_path: Path,
    target_corpus_version: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "mixed-codec-stamps-rekey.db"
    put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
            "projection_case": "current-codec",
        },
        engine_version="one",
    )
    put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "two",
            "projection_case": "pre-codec",
        },
        engine_version="two",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = NULL WHERE engine_version = 'two'"
        )

    projections: dict[str, list[set[str]]] = {"one": [], "two": []}
    original_key_from_stored_row = rekey._key_from_stored_row

    def record_projection(
        row: sqlite3.Row,
        *,
        current_layout: bool = False,
    ) -> dict[str, object]:
        projections[str(row["engine_version"])].append(set(row.keys()))
        return original_key_from_stored_row(
            row,
            current_layout=current_layout,
        )

    monkeypatch.setattr(
        rekey,
        "_key_from_stored_row",
        record_projection,
    )
    result = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
    )

    assert result.rows_updated == 2
    assert len(projections["one"]) == len(projections["two"]) == 2
    assert all("created_at" in row for row in projections["one"])
    assert all("created_at" not in row for row in projections["two"])
    assert all(
        {"payload_bytes", "payload_sha256", "repair_notices_json"} <= row
        for rows in projections.values()
        for row in rows
    )


@pytest.mark.parametrize("dry_run", (True, False), ids=("preview", "update"))
def test_rekey_current_codec_row_refuses_incomplete_full_projection(
    tmp_path: Path,
    target_corpus_version: str,
    dry_run: bool,
) -> None:
    db_path = tmp_path / f"current-codec-missing-full-column-{dry_run}.db"
    key_hash, _payload_bytes = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} DROP COLUMN git_dirty"
        )
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET physics_bucket_sha256 = ? WHERE key_hash = ?",
            ("0" * 64, key_hash),
        )

    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="missing full admission columns: fields=.*git_dirty",
    ):
        rekey.rekey_cache(
            db_path,
            target_corpus_version=target_corpus_version,
            dry_run=dry_run,
        )

    with sqlite3.connect(db_path) as conn:
        (stored_bucket_hash,) = conn.execute(
            f"SELECT physics_bucket_sha256 FROM {rekey.PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert stored_bucket_hash == "0" * 64


def test_rekey_current_layout_ignores_unused_invalid_utf8_text(
    tmp_path: Path,
    target_corpus_version: str,
) -> None:
    db_path = tmp_path / "current-layout-invalid-utf8-rekey.db"
    key_hash, _payload_bytes = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN unused_invalid_text TEXT"
        )
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET unused_invalid_text = CAST(X'80' AS TEXT) WHERE key_hash = ?",
            (key_hash,),
        )
        invalid_text_row = conn.execute(
            f"SELECT typeof(unused_invalid_text), "
            f"CAST(unused_invalid_text AS BLOB) "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert invalid_text_row == ("text", b"\x80")

    result = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
    )

    assert result.rows_before == 1
    assert result.rows_updated == 1
    with sqlite3.connect(db_path) as conn:
        stored = conn.execute(
            f"SELECT corpus_version, engine_version, "
            f"typeof(unused_invalid_text), CAST(unused_invalid_text AS BLOB) "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert stored == (target_corpus_version, "one", "text", b"\x80")


@pytest.mark.parametrize("corruption", ("payload-checksum", "repair-notices"))
def test_rekey_current_layout_still_validates_carried_integrity(
    tmp_path: Path,
    target_corpus_version: str,
    corruption: str,
) -> None:
    db_path = tmp_path / f"current-layout-corrupt-{corruption}.db"
    key_hash, _payload_bytes = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        if corruption == "payload-checksum":
            conn.execute(
                f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
                "SET payload_sha256 = ? WHERE key_hash = ?",
                ("0" * 64, key_hash),
            )
        else:
            conn.execute(
                f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
                "SET repair_notices_json = ? WHERE key_hash = ?",
                ("[", key_hash),
            )

    with pytest.raises(rrd.PT1PersistentStoreCorrupt):
        rekey.rekey_cache(
            db_path,
            target_corpus_version=target_corpus_version,
        )


def test_rekey_current_layout_uses_key_scope_with_full_projection(
    tmp_path: Path,
    target_corpus_version: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "current-layout-rekey-scope.db"
    put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    admission_rows: list[tuple[set[str], dict[str, object]]] = []
    original_admission = rekey._admit_stored_row

    def record_admission(row: object, **kwargs: object) -> object:
        admission_rows.append((set(row.keys()), dict(kwargs)))  # type: ignore[attr-defined]
        return original_admission(row, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(rekey, "_admit_stored_row", record_admission)
    result = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
    )

    assert result.rows_before == 1
    assert result.rows_updated == 1
    assert len(admission_rows) == 2
    for columns, kwargs in admission_rows:
        assert {
            "payload_bytes",
            "payload_sha256",
            "repair_notices_json",
            "law_disclosures_json",
            "git_dirty",
            "physics_bucket_sha256",
        } <= columns
        assert kwargs["store_kind"] == "pt1"
        assert kwargs["scope"] == "key"
        assert kwargs["key_only"] is True
        assert kwargs["validate_store_schema_version"] is True
        assert kwargs["validate_interpolation_domain"] is True


@pytest.mark.parametrize("corruption", ("payload-checksum", "repair-notices"))
@pytest.mark.parametrize("dry_run", (True, False), ids=("preview", "update"))
def test_rekey_current_layout_carried_integrity_fails_in_preview_and_update(
    tmp_path: Path,
    target_corpus_version: str,
    corruption: str,
    dry_run: bool,
) -> None:
    db_path = tmp_path / f"current-layout-corrupt-{corruption}-{dry_run}.db"
    key_hash, _payload_bytes = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        if corruption == "payload-checksum":
            conn.execute(
                f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
                "SET payload_sha256 = ? WHERE key_hash = ?",
                ("0" * 64, key_hash),
            )
        else:
            conn.execute(
                f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
                "SET repair_notices_json = ? WHERE key_hash = ?",
                ("[", key_hash),
            )

    expected_error = (
        "payload hash mismatch"
        if corruption == "payload-checksum"
        else "repair_notices_json is invalid JSON"
    )
    with pytest.raises(rrd.PT1PersistentStoreCorrupt, match=expected_error):
        rekey.rekey_cache(
            db_path,
            target_corpus_version=target_corpus_version,
            dry_run=dry_run,
        )


def test_rekey_current_layout_refuses_text_stored_payload_bytes(
    tmp_path: Path,
    target_corpus_version: str,
) -> None:
    db_path = tmp_path / "current-layout-text-payload-bytes.db"
    key_hash, payload_bytes = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET payload_bytes = CAST(? AS TEXT) WHERE key_hash = ?",
            (sqlite3.Binary(payload_bytes), key_hash),
        )
        stored_type, stored_bytes = conn.execute(
            f"SELECT typeof(payload_bytes), CAST(payload_bytes AS BLOB) "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert (stored_type, stored_bytes) == ("text", payload_bytes)

    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="invalid payload bytes",
    ):
        rekey.rekey_cache(
            db_path,
            target_corpus_version=target_corpus_version,
            dry_run=True,
        )


def test_rekey_current_layout_rejects_null_controls_with_carried_indexes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_corpus_version: str,
) -> None:
    db_path = tmp_path / "current-layout-null-controls-rekey.db"
    original_hash, _payload_bytes = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        (key_bytes,) = conn.execute(
            f"SELECT key_bytes FROM {rekey.PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (original_hash,),
        ).fetchone()
        key = json.loads(bytes(key_bytes))
        key["controls"] = None
        stored_key_bytes = rrd.canonical_json_bytes(key)
        stored_key_hash = rrd._sha256(stored_key_bytes)
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET key_hash = ?, key_sha256 = ?, key_bytes = ? "
            "WHERE key_hash = ?",
            (
                stored_key_hash,
                stored_key_hash,
                sqlite3.Binary(stored_key_bytes),
                original_hash,
            ),
        )

    exact_reader = rrd.PT1PersistentEquilibriumStore(db_path)
    with monkeypatch.context() as query_guard:
        query_guard.setattr(rrd, "_ladder_indexability", lambda *_a, **_kw: None)
        with pytest.raises(
            rrd.PT1PersistentStoreCorrupt,
            match="invalid stored equilibrium replay key controls",
        ):
            exact_reader.get(
                artifact="freeze_gate_curve",
                key=key,
                key_bytes=stored_key_bytes,
                key_hash=stored_key_hash,
            )
    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="invalid stored equilibrium replay key controls",
    ):
        rekey.rekey_cache(
            db_path,
            target_corpus_version=target_corpus_version,
            dry_run=True,
        )


@pytest.mark.parametrize(
    "codec_stamp",
    ("current", "null", "stale"),
)
def test_rekey_current_layout_rejects_legacy_stamp(
    tmp_path: Path,
    target_corpus_version: str,
    codec_stamp: str,
) -> None:
    db_path = tmp_path / "current-layout-legacy-stamp.db"
    key_hash, _payload_bytes = put_rekey_gate_row(
        db_path,
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        },
        engine_version="one",
    )
    with sqlite3.connect(db_path) as conn:
        (current_codec_version,) = conn.execute(
            f"SELECT payload_codec_version "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        if codec_stamp == "null":
            stored_codec_version = None
        elif codec_stamp == "stale":
            stored_codec_version = current_codec_version + 1
        else:
            stored_codec_version = current_codec_version
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = 'pt1', payload_codec_version = ? "
            "WHERE key_hash = ?",
            (stored_codec_version, key_hash),
        )

    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="store schema version drift",
    ):
        rekey.rekey_cache(
            db_path,
            target_corpus_version=target_corpus_version,
            dry_run=True,
        )


def test_rekey_legacy_stamp_with_h40_column_preserves_stamp_and_payload(
    tmp_path: Path,
    target_corpus_version: str,
) -> None:
    db_path = tmp_path / "legacy-pt1-h40-rekey.db"
    _write_rekeyable_rows(db_path, ("one",))
    with sqlite3.connect(db_path) as conn:
        old_hash, original_key_bytes = conn.execute(
            f"SELECT key_hash, key_bytes FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
        off_centre_key = json.loads(bytes(original_key_bytes))
        off_centre_key["composition_mol_fraction"] = [["SiO2", 0.123456]]
        off_centre_key["controls"] = {"T_K": 1234.567}
        off_centre_key_bytes = rekey.canonical_json_bytes(off_centre_key)
        off_centre_hash = hashlib.sha256(off_centre_key_bytes).hexdigest()
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET key_hash = ?, key_sha256 = ?, key_bytes = ? "
            "WHERE key_hash = ?",
            (
                off_centre_hash,
                off_centre_hash,
                sqlite3.Binary(off_centre_key_bytes),
                old_hash,
            ),
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN store_schema_version TEXT"
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN artifact TEXT"
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN payload_bytes BLOB"
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN physics_bucket_h40_distance REAL"
        )
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = 'pt1', artifact = ?, payload_bytes = ?",
            ("equilibrium_post_record", sqlite3.Binary(b"opaque legacy payload")),
        )
        before = conn.execute(
            f"SELECT key_hash, key_bytes, payload_bytes "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()

    result = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
    )

    assert result.rows_updated == 1
    with sqlite3.connect(db_path) as conn:
        after = conn.execute(
            f"SELECT key_hash, store_schema_version, payload_bytes, "
            "physics_bucket_h40_distance, key_bytes "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert after[0] != before[0]
    assert after[1:3] == ("pt1", before[2])
    rekeyed_key = json.loads(bytes(after[4]))
    expected_h40 = independent_ladder_distance(
        rekeyed_key,
        sig_figs=float(dict(rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS)["h40"]),
        include_controls=False,
    )
    assert expected_h40 > 0.0
    assert after[3] == expected_h40


def test_rekey_compact_table_overlapping_preflight_signature(
    tmp_path: Path,
    target_corpus_version: str,
) -> None:
    db_path = tmp_path / "compact-preflight-overlap-rekey.db"
    _write_rekeyable_rows(db_path, ("one",))
    opaque_payload = b"opaque compact rekey payload"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN artifact TEXT"
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN payload_bytes BLOB"
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN payload_sha256 TEXT"
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN repair_notices_json TEXT"
        )
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET artifact = ?, payload_bytes = ?, payload_sha256 = ?, "
            "repair_notices_json = ?",
            (
                "equilibrium_post_record",
                sqlite3.Binary(opaque_payload),
                hashlib.sha256(opaque_payload).hexdigest(),
                '[{"kind":"legacy"}]',
            ),
        )

    result = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
    )

    assert result.rows_updated == 1
    with sqlite3.connect(db_path) as conn:
        stored_payload, stored_hash, stored_notices = conn.execute(
            f"SELECT payload_bytes, payload_sha256, repair_notices_json "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert bytes(stored_payload) == opaque_payload
    assert stored_hash == hashlib.sha256(opaque_payload).hexdigest()
    assert stored_notices == '[{"kind":"legacy"}]'


def test_rekey_compact_invalid_utf8_disclosures_survive_preview_and_update(
    tmp_path: Path,
    target_corpus_version: str,
) -> None:
    db_path = tmp_path / "compact-invalid-utf8-disclosures.db"
    _write_rekeyable_rows(db_path, ("one",))
    opaque_payload = b"opaque compact rekey payload"
    invalid_disclosures = b"\x80\xff"
    with sqlite3.connect(db_path) as conn:
        for column, declaration in (
            ("artifact", "TEXT"),
            ("payload_bytes", "BLOB"),
            ("payload_sha256", "TEXT"),
            ("repair_notices_json", "TEXT"),
            ("law_disclosures_json", "TEXT"),
        ):
            conn.execute(
                f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
                f"ADD COLUMN {column} {declaration}"
            )
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET artifact = ?, payload_bytes = ?, payload_sha256 = ?, "
            "repair_notices_json = ?, law_disclosures_json = CAST(? AS TEXT)",
            (
                "equilibrium_post_record",
                sqlite3.Binary(opaque_payload),
                hashlib.sha256(opaque_payload).hexdigest(),
                '[{"kind":"legacy"}]',
                sqlite3.Binary(invalid_disclosures),
            ),
        )
        raw_disclosures = conn.execute(
            f"SELECT typeof(law_disclosures_json), "
            f"CAST(law_disclosures_json AS BLOB) "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert raw_disclosures == ("text", invalid_disclosures)

    preview = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
        dry_run=True,
    )
    assert preview.rows_before == 1
    assert preview.rows_updated == 0

    updated = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
    )

    with sqlite3.connect(db_path) as conn:
        stored_disclosures = conn.execute(
            f"SELECT typeof(law_disclosures_json), "
            f"CAST(law_disclosures_json AS BLOB) "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert updated.rows_updated == 1
    assert stored_disclosures == ("text", invalid_disclosures)


@pytest.mark.parametrize(
    "corruption",
    ("payload-checksum", "repair-notices"),
)
def test_rekey_compact_pre_codec_rows_validate_carried_integrity(
    tmp_path: Path,
    target_corpus_version: str,
    corruption: str,
) -> None:
    db_path = tmp_path / f"compact-integrity-{corruption}.sqlite"
    _write_rekeyable_rows(db_path, ("one",))
    opaque_payload = b"opaque compact rekey payload"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN artifact TEXT"
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN payload_bytes BLOB"
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN payload_sha256 TEXT"
        )
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN repair_notices_json TEXT"
        )
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET artifact = ?, payload_bytes = ?, payload_sha256 = ?, "
            "repair_notices_json = ?",
            (
                "equilibrium_post_record",
                sqlite3.Binary(opaque_payload),
                hashlib.sha256(opaque_payload).hexdigest(),
                '[{"kind":"legacy"}]',
            ),
        )
        old_key_hash, carried_checksum, carried_notices = conn.execute(
            f"SELECT key_hash, payload_sha256, repair_notices_json "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
        if corruption == "payload-checksum":
            carried_checksum = "0" * 64
            conn.execute(
                f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
                "SET payload_sha256 = ?",
                (carried_checksum,),
            )
        else:
            carried_notices = "["
            conn.execute(
                f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
                "SET repair_notices_json = ?",
                (carried_notices,),
            )

    if corruption == "repair-notices":
        with pytest.raises(
            rrd.PT1PersistentStoreCorrupt,
            match="repair_notices_json is invalid JSON",
        ):
            rekey.rekey_cache(
                db_path,
                target_corpus_version=target_corpus_version,
            )
        result = None
    else:
        result = rekey.rekey_cache(
            db_path,
            target_corpus_version=target_corpus_version,
        )

    with sqlite3.connect(db_path) as conn:
        stored_key_hash, stored_payload, stored_checksum, stored_notices = conn.execute(
            f"SELECT key_hash, payload_bytes, payload_sha256, repair_notices_json "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    if corruption == "repair-notices":
        assert stored_key_hash == old_key_hash
    else:
        assert result is not None and result.rows_updated == 1
        assert stored_key_hash != old_key_hash
    assert bytes(stored_payload) == opaque_payload
    assert stored_checksum == carried_checksum
    assert stored_notices == carried_notices


def test_rekey_legacy_stamp_rejects_overflowing_key_as_corrupt(
    tmp_path: Path,
    target_corpus_version: str,
) -> None:
    db_path = tmp_path / "legacy-overflow-key-cache.db"
    _write_rekeyable_rows(db_path, ("one",))
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN store_schema_version TEXT"
        )
        key_hash, key_bytes = conn.execute(
            f"SELECT key_hash, key_bytes FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
        overflow_key_bytes = bytes(key_bytes)[:-1] + b',"overflow":1e400}'
        overflow_hash = hashlib.sha256(overflow_key_bytes).hexdigest()
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET key_hash = ?, key_sha256 = ?, key_bytes = ?, "
            "store_schema_version = 'pt1' WHERE key_hash = ?",
            (
                overflow_hash,
                overflow_hash,
                sqlite3.Binary(overflow_key_bytes),
                key_hash,
            ),
        )

    with pytest.raises(rrd.PT1PersistentStoreCorrupt):
        rekey.rekey_cache(
            db_path,
            target_corpus_version=target_corpus_version,
            dry_run=True,
        )


def test_rekey_wraps_unindexable_stored_key_as_corrupt_and_rolls_back(
    tmp_path: Path,
    target_corpus_version: str,
) -> None:
    db_path = tmp_path / "legacy-subnormal-key-cache.db"
    _write_rekeyable_rows(db_path, ("one",))
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN physics_bucket_h40_distance REAL"
        )
        key_hash, key_bytes = conn.execute(
            f"SELECT key_hash, key_bytes FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
        key = json.loads(bytes(key_bytes))
        key["controls"] = {"T_K": 5e-324}
        stored_key_bytes = rekey.canonical_json_bytes(key)
        stored_key_hash = hashlib.sha256(stored_key_bytes).hexdigest()
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET key_hash = ?, key_sha256 = ?, key_bytes = ? "
            "WHERE key_hash = ?",
            (
                stored_key_hash,
                stored_key_hash,
                stored_key_bytes,
                key_hash,
            ),
        )
        before = conn.execute(
            f"SELECT key_hash, key_sha256, key_bytes, engine_version, "
            f"corpus_version, physics_bucket_h40_distance "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()

    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="stored request key is not indexable",
    ):
        rekey.rekey_cache(
            db_path,
            target_corpus_version=target_corpus_version,
        )

    with sqlite3.connect(db_path) as conn:
        after = conn.execute(
            f"SELECT key_hash, key_sha256, key_bytes, engine_version, "
            f"corpus_version, physics_bucket_h40_distance "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert after == before


@pytest.mark.parametrize(
    "repair_notices_json",
    ['[{"kind":"rekey_repair"}]', "[]", None],
)
def test_rekey_preserves_repair_notice_values(
    tmp_path: Path,
    target_corpus_version: str,
    repair_notices_json: str | None,
) -> None:
    db_path = tmp_path / "notice-cache.db"
    _write_rekeyable_rows(db_path, ("one",))
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN repair_notices_json TEXT"
        )
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET repair_notices_json = ? WHERE engine_version = 'one'",
            (repair_notices_json,),
        )

    result = rekey.rekey_cache(
        db_path,
        target_corpus_version=target_corpus_version,
    )

    assert result.rows_updated == 1
    with sqlite3.connect(db_path) as conn:
        (stored,) = conn.execute(
            f"SELECT repair_notices_json FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert stored == repair_notices_json
