from __future__ import annotations

import json
import math
import os
import pathlib
import sqlite3
import struct

import pytest

from scripts import cache_convert
from scripts import regenerate_cache_identity_goldens


ROOT = pathlib.Path(__file__).resolve().parents[1]
LEGACY_DB = ROOT / "docs-private" / "recipe-db" / "reduced-real.db"


def test_legacy_payload_checksum_mismatch_uses_conversion_error():
    row = cache_convert._load_cache_conversion_fixture_row()
    row["payload_sha256"] = "0" * 64

    with pytest.raises(
        cache_convert.ConversionError,
        match="legacy payload SHA disagrees",
    ):
        cache_convert.materialize_legacy_row(row, "0" * 64)


def test_encoder_default_materialization_matches_explicit_defaults():
    omitted = cache_convert.materialize_alphamelts_engine_config(
        {"model": "MELTSv1.0.2"}, resolved_mode="subprocess"
    )
    explicit = cache_convert.materialize_alphamelts_engine_config(
        {
            "model": "MELTSv1.0.2",
            "mode": "subprocess",
            "redox_buffer": None,
            "fO2_offset": None,
            "Fe3Fet_Liq": None,
            "require_petthermotools": False,
        }
    )

    assert omitted == explicit
    assert cache_convert.encode("rr-engine-config-v1", omitted) == cache_convert.encode(
        "rr-engine-config-v1", explicit
    )


def test_encoder_dual_rail_float_coherence():
    value = 0.1
    identity = cache_convert.encode("rr-test-v1", {"value": value})
    display = cache_convert.display_json({"value": value})
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE rail(value REAL) STRICT")
    connection.execute("INSERT INTO rail(value) VALUES (?)", (value,))
    scalar = connection.execute("SELECT value FROM rail").fetchone()[0]

    assert json.loads(identity)["value"]["value"] == {"$f64": value.hex()}
    assert display == '{"value":0.1}'
    assert struct.pack(">d", scalar) == struct.pack(">d", value)


def test_encoder_normalizes_negative_zero_to_positive_zero():
    negative = cache_convert.encode("rr-test-v1", {"value": -0.0})
    positive = cache_convert.encode("rr-test-v1", {"value": 0.0})

    assert negative == positive
    assert cache_convert.display_json({"value": -0.0}) == '{"value":0.0}'
    assert struct.pack(">d", cache_convert._f64(-0.0, "test")) == struct.pack(
        ">d", 0.0
    )
    assert math.copysign(1.0, cache_convert._f64(-0.0, "test")) == 1.0


def test_account_vector_uses_exact_builtin_tuple_and_sorted_extensions():
    vector = cache_convert.ordered_account_species_vector(
        {
            "process.cleaned_melt": {"SiO2": 1.0},
            "z.extension": {"XeO": 2.0},
            "a.extension": {},
        }
    )
    accounts = tuple(row[0] for row in vector)

    assert accounts[:4] == cache_convert.BACKEND_REACTIVE_ACCOUNTS
    assert accounts[4:] == ("a.extension", "z.extension")
    assert tuple(cache_convert.BACKEND_REACTIVE_ACCOUNTS) == (
        "process.cleaned_melt",
        "process.spent_reductant_residue",
        "process.metal_phase",
        "process.overhead_gas",
    )
    assert all(row[1] for row in vector[:4])


def test_cache_identity_golden_matches_executable_generators():
    # 2026-08-05 batch data fold (1a1ab47, 7e6bebc, d1b4f5d): regenerated via
    # scripts/regenerate_cache_identity_goldens.py after functional data hashes
    # advanced for carrier/P catalogs and MC-1 feedstock trace payloads.
    expected = json.loads(
        regenerate_cache_identity_goldens.GOLDEN.read_text(encoding="utf-8")
    )
    actual = regenerate_cache_identity_goldens.build_payload()

    assert actual == expected
    assert all(actual["embedded_sql_parity"].values())
    assert actual["migration_collision_outcomes"] == {
        "coalesced_source_count": 2,
        "first": "inserted",
        "migrated_rows": 0,
        "missing_determinants": "quarantined-missing-determinants",
        "payload_conflict": "quarantined-conflicting-payload",
        "quarantine_rows": 3,
        "real_tables_exercised": True,
        "version_only_duplicate": "coalesced-identical-payload",
    }


def test_cache_identity_migration_fixture_uses_real_converter_path(monkeypatch):
    calls = 0
    real_insert = cache_convert._insert_materialized

    def observed_insert(connection, materialized):
        nonlocal calls
        calls += 1
        return real_insert(connection, materialized)

    monkeypatch.setattr(cache_convert, "_insert_materialized", observed_insert)

    outcomes = cache_convert.execute_cache_identity_migration_fixture()

    assert calls == 1
    assert outcomes["real_tables_exercised"] is True
    assert outcomes["coalesced_source_count"] == 2
    assert outcomes["migrated_rows"] == 0
    assert outcomes["quarantine_rows"] == 3


def test_new_physics_key_shape_without_schema_version_converts():
    row = cache_convert._load_cache_conversion_fixture_row()
    physics = json.loads(row["physics_key_bytes"])
    del physics["schema_version"]
    row["physics_key_bytes"] = json.dumps(
        physics, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode()
    row["physics_bucket_sha256"] = cache_convert.sha256_bytes(
        row["physics_key_bytes"]
    )

    materialized = cache_convert.materialize_legacy_row(row, "0" * 64)

    assert materialized.source_rowid == row["legacy_rowid"]
    assert materialized.source_key_bytes == row["key_bytes"]
    assert materialized.source_payload_bytes == row["payload_bytes"]


def test_legacy_physics_key_shape_with_schema_version_still_converts():
    row = cache_convert._load_cache_conversion_fixture_row()
    materialized = cache_convert.materialize_legacy_row(row, "0" * 64)

    assert materialized.source_rowid == row["legacy_rowid"]
    assert materialized.source_key_bytes == row["key_bytes"]
    assert materialized.source_payload_bytes == row["payload_bytes"]


@pytest.mark.parametrize(
    "repair_notices_json",
    ['[{"kind":"convert_repair"}]', "[]", None],
)
def test_cache_convert_preserves_repair_notice_value_in_provenance(
    repair_notices_json: str | None,
) -> None:
    row = cache_convert._load_cache_conversion_fixture_row()
    row["repair_notices_json"] = repair_notices_json

    materialized = cache_convert.materialize_legacy_row(row, "0" * 64)

    provenance = json.loads(materialized.alpha["capture_provenance_json"])
    assert provenance["repair_notices_json"] == repair_notices_json


def test_physics_key_schema_column_mismatch_is_rejected():
    row = cache_convert._load_cache_conversion_fixture_row()
    row["physics_bucket_schema_version"] = "mismatched-store-schema"

    with pytest.raises(
        cache_convert.ConversionError, match="physics bucket schema version mismatch"
    ):
        cache_convert.materialize_legacy_row(row, "0" * 64)


@pytest.mark.parametrize("first_kind", ["absent", "empty"])
def test_collision_policy_coalesces_absent_and_empty_backend_diagnostics(
    first_kind,
):
    source_sha = "0" * 64
    base = cache_convert._load_cache_conversion_fixture_row()
    absent_row = cache_convert._clone_cache_conversion_fixture_row(base, rowid=1)
    empty_row = cache_convert._clone_cache_conversion_fixture_row(
        base, rowid=2, engine_version="fixture-engine-version-2"
    )
    empty_payload = json.loads(empty_row["payload_bytes"])
    empty_payload["alphamelts_diagnostics"]["backend_diagnostics"] = {}
    empty_row["payload_bytes"] = json.dumps(
        empty_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode()
    empty_row["payload_sha256"] = cache_convert.sha256_bytes(
        empty_row["payload_bytes"]
    )
    absent = cache_convert.materialize_legacy_row(absent_row, source_sha)
    empty = cache_convert.materialize_legacy_row(empty_row, source_sha)
    first, second = (absent, empty) if first_kind == "absent" else (empty, absent)
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    try:
        cache_convert._ensure_destination_schema(
            connection, source_sha256=source_sha, created_at="2000-01-01T00:00:00Z"
        )

        assert (
            cache_convert._insert_materialized_with_collision_policy(
                connection, first
            )
            == "inserted"
        )
        assert (
            cache_convert._insert_materialized_with_collision_policy(
                connection, second
            )
            == "coalesced-identical-payload"
        )
        assert connection.execute(
            "SELECT count(*) FROM rr_conversion_quarantine"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT count(*) FROM rr_input_states"
        ).fetchone()[0] == 1
    finally:
        connection.close()


def test_collision_policy_still_quarantines_genuine_payload_conflict():
    source_sha = "0" * 64
    base = cache_convert._load_cache_conversion_fixture_row()
    first_row = cache_convert._clone_cache_conversion_fixture_row(base, rowid=1)
    conflict_row = cache_convert._clone_cache_conversion_fixture_row(
        base,
        rowid=2,
        engine_version="fixture-engine-version-2",
        conflict_payload=True,
    )
    conflict_payload = json.loads(conflict_row["payload_bytes"])
    conflict_payload["alphamelts_diagnostics"]["backend_diagnostics"] = {}
    conflict_row["payload_bytes"] = json.dumps(
        conflict_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode()
    conflict_row["payload_sha256"] = cache_convert.sha256_bytes(
        conflict_row["payload_bytes"]
    )
    first = cache_convert.materialize_legacy_row(first_row, source_sha)
    conflict = cache_convert.materialize_legacy_row(conflict_row, source_sha)
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    try:
        cache_convert._ensure_destination_schema(
            connection, source_sha256=source_sha, created_at="2000-01-01T00:00:00Z"
        )

        assert (
            cache_convert._insert_materialized_with_collision_policy(
                connection, first
            )
            == "inserted"
        )
        assert (
            cache_convert._insert_materialized_with_collision_policy(
                connection, conflict
            )
            == "quarantined-conflicting-payload"
        )
        assert connection.execute(
            "SELECT count(*) FROM rr_conversion_quarantine"
        ).fetchone()[0] == 2
        assert connection.execute(
            "SELECT count(*) FROM rr_input_states"
        ).fetchone()[0] == 0
    finally:
        connection.close()


def test_path_gate_rejects_database_and_report_aliases(tmp_path):
    source = tmp_path / "source.db"
    source.write_bytes(b"immutable-source")
    destination = tmp_path / "destination.db"
    report = tmp_path / "report.json"

    with pytest.raises(cache_convert.ConversionError, match="must all differ"):
        cache_convert.convert_database(source, destination, source)
    with pytest.raises(cache_convert.ConversionError, match="must all differ"):
        cache_convert.convert_database(source, destination, destination)

    os.link(source, destination)
    with pytest.raises(cache_convert.ConversionError, match="same file as the source"):
        cache_convert.convert_database(source, destination, report)
    assert source.read_bytes() == b"immutable-source"


def test_path_gate_rejects_source_and_destination_sidecars(tmp_path):
    source = tmp_path / "source.db"
    source.write_bytes(b"immutable-source")
    source_wal = pathlib.Path(str(source) + "-wal")
    source_wal.write_bytes(b"live-wal")
    destination = tmp_path / "destination.db"

    with pytest.raises(cache_convert.ConversionError, match="source SQLite sidecar"):
        cache_convert.convert_database(source, destination, source_wal)
    with pytest.raises(cache_convert.ConversionError, match="source SQLite sidecar"):
        cache_convert.convert_database(
            source, pathlib.Path(str(source) + "-shm"), tmp_path / "report.json"
        )

    assert source.read_bytes() == b"immutable-source"
    assert source_wal.read_bytes() == b"live-wal"


@pytest.mark.parametrize("row_ids", [None, [1]])
def test_converter_ignores_invalid_text_disclosure_and_keeps_unknown(
    tmp_path, row_ids
):
    from simulator.vapour_rail.run_disclosure import stored_disclosures_known

    source_row = cache_convert._load_cache_conversion_fixture_row()
    source_row.pop("legacy_rowid")
    columns = tuple(source_row)
    quoted_columns = tuple(f'"{column}"' for column in columns)
    source = tmp_path / "source-with-invalid-disclosure.db"
    with sqlite3.connect(source) as connection:
        connection.execute(
            "CREATE TABLE reduced_real_metadata(key TEXT PRIMARY KEY, value TEXT)"
        )
        connection.execute(
            "INSERT INTO reduced_real_metadata VALUES ('store_schema_version', ?)",
            (source_row["store_schema_version"],),
        )
        column_definitions = ", ".join(quoted_columns)
        connection.execute(
            "CREATE TABLE reduced_real_equilibrium_payloads ("
            f"{column_definitions}, law_disclosures_json TEXT)"
        )
        placeholders = ", ".join("?" for _ in columns)
        connection.execute(
            "INSERT INTO reduced_real_equilibrium_payloads ("
            f"{', '.join(quoted_columns)}, law_disclosures_json) VALUES ("
            f"{placeholders}, CAST(X'FF' AS TEXT))",
            tuple(source_row[column] for column in columns),
        )
        assert connection.execute(
            "SELECT typeof(law_disclosures_json), "
            "CAST(law_disclosures_json AS BLOB) "
            "FROM reduced_real_equilibrium_payloads"
        ).fetchone() == ("text", b"\xff")

    destination = tmp_path / "converted.db"
    report = cache_convert.convert_database(
        source,
        destination,
        tmp_path / "conversion-report.json",
        row_ids=row_ids,
        enforce_expected_counts=False,
        require_sibling=False,
    )

    assert report["status"] == "complete", report["failures"]
    with sqlite3.connect(destination) as connection:
        row = connection.execute(
            "SELECT capture_provenance_json FROM rr_alphamelts_outputs"
        ).fetchone()
        assert connection.execute(
            "SELECT COUNT(*) FROM rr_alphamelts_outputs"
        ).fetchone()[0] == 1
    assert row is not None
    converted_provenance = json.loads(row[0])
    assert "law_disclosures" not in converted_provenance
    assert not stored_disclosures_known(converted_provenance)


def test_source_snapshot_identity_includes_committed_wal_state(tmp_path):
    source = tmp_path / "source.db"
    writer = sqlite3.connect(source)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE values_table(value TEXT)")
        writer.execute("INSERT INTO values_table VALUES ('before')")
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        before = cache_convert._source_snapshot(source)
        main_before = cache_convert.file_sha256(source)

        writer.execute("INSERT INTO values_table VALUES ('wal-only')")
        writer.commit()

        assert cache_convert.file_sha256(source) == main_before
        after = cache_convert._source_snapshot(source)
        assert after["sha256"] != before["sha256"]
    finally:
        writer.close()


def test_destination_checkpoint_reports_blocking_reader(tmp_path):
    destination = tmp_path / "destination.db"
    writer = sqlite3.connect(destination)
    reader = sqlite3.connect(destination)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE values_table(value TEXT)")
        writer.execute("INSERT INTO values_table VALUES ('before')")
        writer.commit()
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM values_table").fetchall()
        writer.execute("INSERT INTO values_table VALUES ('after')")
        writer.commit()

        checkpoint = cache_convert._checkpoint_destination(writer, destination)

        assert checkpoint["verified"] is False
        assert checkpoint["busy"] == 1
        assert checkpoint["wal_size"] > 0
    finally:
        reader.close()
        writer.close()


def test_conversion_cannot_report_complete_when_checkpoint_is_unverified(
    tmp_path, monkeypatch
):
    source = tmp_path / "source.db"
    with sqlite3.connect(source) as connection:
        connection.execute(
            "CREATE TABLE reduced_real_metadata(key TEXT PRIMARY KEY, value TEXT)"
        )
        connection.execute(
            "INSERT INTO reduced_real_metadata VALUES "
            "('store_schema_version', 'test-v1')"
        )
        connection.execute(
            "CREATE TABLE reduced_real_equilibrium_payloads(value TEXT)"
        )
    checkpoint = {
        "busy": 1,
        "log_frames": 2,
        "checkpointed_frames": 1,
        "wal_size": 4096,
        "verified": False,
    }
    monkeypatch.setattr(
        cache_convert,
        "_checkpoint_destination",
        lambda connection, path: dict(checkpoint),
    )

    report = cache_convert.convert_database(
        source,
        tmp_path / "destination.db",
        tmp_path / "report.json",
        enforce_expected_counts=False,
    )

    assert report["status"] == "failed"
    assert report["destination_checkpoint"] == checkpoint
    assert any(
        failure["error_type"] == "DestinationCheckpointError"
        for failure in report["failures"]
    )


def test_row_count_reconciliation_failure_is_typed(tmp_path, monkeypatch):
    source = tmp_path / "source.db"
    with sqlite3.connect(source) as connection:
        connection.execute(
            "CREATE TABLE reduced_real_metadata(key TEXT PRIMARY KEY, value TEXT)"
        )
        connection.execute(
            "INSERT INTO reduced_real_metadata VALUES "
            "('store_schema_version', 'test-v1')"
        )
        connection.execute(
            "CREATE TABLE reduced_real_equilibrium_payloads(value TEXT)"
        )
    expected_counts = {name: 0 for name in cache_convert.EXPECTED_COUNTS}
    expected_counts["rr_input_states"] = 1
    monkeypatch.setattr(cache_convert, "EXPECTED_COUNTS", expected_counts)

    report = cache_convert.convert_database(
        source,
        tmp_path / "destination.db",
        tmp_path / "report.json",
    )

    assert report["status"] == "failed"
    assert report["row_count_reconciliation"]["rr_input_states"] == {
        "expected": 1,
        "actual": 0,
        "match": False,
    }
    assert report["failures"] == [
        {
            "error_type": "RowCountReconciliationError",
            "error": "destination row counts do not match expected counts",
            "tables": {
                "rr_input_states": {
                    "expected": 1,
                    "actual": 0,
                }
            },
        }
    ]


@pytest.mark.skipif(not LEGACY_DB.exists(), reason="private reduced-real corpus absent")
def test_source_connection_is_uri_readonly_and_query_only():
    connection = cache_convert.open_source_readonly(LEGACY_DB)
    try:
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE forbidden_write(value TEXT)")
    finally:
        connection.close()


@pytest.mark.skipif(not LEGACY_DB.exists(), reason="private reduced-real corpus absent")
def test_alpha_preflight_is_independent_of_follower_validation():
    connection = cache_convert.open_source_readonly(LEGACY_DB)
    try:
        source = dict(
            connection.execute(
                "SELECT rowid AS legacy_rowid, * FROM reduced_real_equilibrium_payloads WHERE rowid=1"
            ).fetchone()
        )
    finally:
        connection.close()
    payload = json.loads(source["payload_bytes"])
    payload["last_vapor_pressure_diagnostic"]["future_unknown"] = "preserve-me"
    payload_bytes = json.dumps(
        payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    source["payload_bytes"] = payload_bytes
    source["payload_sha256"] = cache_convert.sha256_bytes(payload_bytes)

    alpha = cache_convert.materialize_legacy_row(
        source, "0" * 64, include_followers=False
    )
    assert alpha.vaporock is None
    assert alpha.sulfsat is None
    with pytest.raises(cache_convert.UnknownFieldError, match="future_unknown"):
        cache_convert.materialize_legacy_row(source, "0" * 64)

    incomplete = dict(source)
    incomplete_payload = json.loads(source["payload_bytes"])
    incomplete_payload["last_vapor_pressure_diagnostic"].pop("future_unknown")
    incomplete_payload["last_vapor_pressure_diagnostic"].pop(
        "vapor_pressures_Pa"
    )
    incomplete_bytes = json.dumps(
        incomplete_payload,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    incomplete["payload_bytes"] = incomplete_bytes
    incomplete["payload_sha256"] = cache_convert.sha256_bytes(incomplete_bytes)
    assert cache_convert.materialize_legacy_row(
        incomplete, "0" * 64, include_followers=False
    ).vaporock is None
    with pytest.raises(cache_convert.ConversionError, match="missing fields"):
        cache_convert.materialize_legacy_row(incomplete, "0" * 64)


@pytest.mark.skipif(not LEGACY_DB.exists(), reason="private reduced-real corpus absent")
def test_future_vaporock_species_is_retained_generically_with_byte_parity(tmp_path):
    connection = cache_convert.open_source_readonly(LEGACY_DB)
    try:
        source = dict(
            connection.execute(
                "SELECT rowid AS legacy_rowid, * FROM reduced_real_equilibrium_payloads WHERE rowid=1"
            ).fetchone()
        )
    finally:
        connection.close()
    payload = json.loads(source["payload_bytes"])
    payload["last_vapor_pressure_diagnostic"]["vaporock_full_speciation_Pa"][
        "XeFuture"
    ] = 1.25
    payload_bytes = json.dumps(
        payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    source["payload_bytes"] = payload_bytes
    source["payload_sha256"] = cache_convert.sha256_bytes(payload_bytes)
    materialized = cache_convert.materialize_legacy_row(source, "0" * 64)

    assert "XeFuture" in json.loads(
        materialized.vaporock["vaporock_full_speciation_Pa_json"]
    )
    assert [
        "/last_vapor_pressure_diagnostic/vaporock_full_speciation_Pa/XeFuture",
        "present",
    ] in materialized.compatibility_shape["paths"]
    destination = cache_convert._open_destination(
        tmp_path / "cache-v2.db", source_sha256="0" * 64, created_at="2026-07-10T00:00:00Z"
    )
    try:
        destination.execute("BEGIN IMMEDIATE")
        cache_convert._insert_materialized(destination, materialized)
        assert cache_convert.verify_inserted_row(destination, materialized) == {
            "key": True,
            "payload": True,
        }
        destination.commit()
    finally:
        destination.close()


@pytest.mark.skipif(not LEGACY_DB.exists(), reason="private reduced-real corpus absent")
@pytest.mark.parametrize("state", ["populated", "zero", "null", "absent"])
def test_typed_liquid_outputs_round_trip_populated_zero_null_and_absent(tmp_path, state):
    connection = cache_convert.open_source_readonly(LEGACY_DB)
    try:
        source = dict(
            connection.execute(
                "SELECT rowid AS legacy_rowid, * FROM "
                "reduced_real_equilibrium_payloads WHERE rowid=1"
            ).fetchone()
        )
    finally:
        connection.close()

    payload = json.loads(source["payload_bytes"])
    equilibrium = payload["equilibrium_result"]
    if state == "populated":
        equilibrium["liquid_density_kg_m3"] = 2638.918
        equilibrium["liquid_viscosity_Pa_s"] = 2.5
    elif state == "zero":
        equilibrium["liquid_density_kg_m3"] = 0.0
        equilibrium["liquid_viscosity_Pa_s"] = 0.0
    elif state == "null":
        equilibrium["liquid_density_kg_m3"] = None
        equilibrium["liquid_viscosity_Pa_s"] = None
    else:
        equilibrium.pop("liquid_density_kg_m3", None)
        equilibrium.pop("liquid_viscosity_Pa_s", None)
    payload_bytes = json.dumps(
        payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    source["payload_bytes"] = payload_bytes
    source["payload_sha256"] = cache_convert.sha256_bytes(payload_bytes)

    materialized = cache_convert.materialize_legacy_row(source, "0" * 64)
    expected_density = {"populated": 2638.918, "zero": 0.0}.get(state)
    expected_viscosity = {"populated": 2.5, "zero": 0.0}.get(state)
    assert materialized.alpha["liquid_density_kg_m3"] == expected_density
    assert materialized.alpha["liquid_viscosity_Pa_s"] == expected_viscosity

    destination = cache_convert._open_destination(
        tmp_path / "cache-v2.db",
        source_sha256="0" * 64,
        created_at="2026-07-10T00:00:00Z",
    )
    try:
        cache_convert._insert_materialized(destination, materialized)
        reconstructed = json.loads(
            cache_convert.reconstruct_legacy_payload(destination, 1)
        )["equilibrium_result"]
        present = state != "absent"
        assert ("liquid_density_kg_m3" in reconstructed) is present
        assert ("liquid_viscosity_Pa_s" in reconstructed) is present
        if state != "absent":
            assert reconstructed["liquid_density_kg_m3"] == expected_density
            assert reconstructed["liquid_viscosity_Pa_s"] == expected_viscosity
        assert cache_convert.verify_inserted_row(destination, materialized) == {
            "key": True,
            "payload": True,
        }
    finally:
        destination.close()


def test_follower_rejection_tally_names_the_failing_engine():
    report = cache_convert._new_report({"sha256": "0" * 64}, 1)
    cache_convert._mark_failed_tables(
        report,
        None,
        cache_convert.UnknownFieldError(
            "VapoRock confirmation/zero-reason alternatives invalid"
        ),
        phase="followers",
    )

    assert report["tables"]["rr_vaporock_outputs"]["rejected"] == 1
    assert report["tables"]["rr_alphamelts_outputs"]["rejected"] == 0
    assert report["result_class_counts"]["vaporock"]["success"] == 0


@pytest.mark.skipif(not LEGACY_DB.exists(), reason="private reduced-real corpus absent")
def test_writer_gate_rejects_independent_projection_mutations():
    connection = cache_convert.open_source_readonly(LEGACY_DB)
    try:
        source = connection.execute(
            "SELECT rowid AS legacy_rowid, * FROM reduced_real_equilibrium_payloads WHERE rowid=1"
        ).fetchone()
    finally:
        connection.close()

    typed = cache_convert.materialize_legacy_row(source, "0" * 64)
    typed.alpha["temperature_C"] += 1.0
    typed.projection_snapshot["alphamelts"]["temperature_C"] = typed.alpha[
        "temperature_C"
    ]
    with pytest.raises(cache_convert.CanonicalizationError, match="typed scalar disagrees"):
        cache_convert._writer_gate(typed)

    structured = cache_convert.materialize_legacy_row(source, "0" * 64)
    structured.alpha["native_input_json"] = "{}"
    structured.projection_snapshot["alphamelts"]["native_input_json"] = "{}"
    with pytest.raises(cache_convert.CanonicalizationError, match="display projection"):
        cache_convert._writer_gate(structured)

    hashed = cache_convert.materialize_legacy_row(source, "0" * 64)
    hashed.alpha["engine_config_sha256"] = "0" * 64
    hashed.projection_snapshot["alphamelts"]["engine_config_sha256"] = "0" * 64
    with pytest.raises(cache_convert.CanonicalizationError, match="config hash mismatch"):
        cache_convert._writer_gate(hashed)

    canonical_null = cache_convert.materialize_legacy_row(source, "0" * 64)
    canonical_null.hub["requested_temperature_C"] = 1000.0
    canonical_null.projection_snapshot["hub"]["requested_temperature_C"] = 1000.0
    with pytest.raises(cache_convert.CanonicalizationError, match="typed scalar disagrees"):
        cache_convert._writer_gate(canonical_null)


@pytest.mark.skipif(not LEGACY_DB.exists(), reason="private reduced-real corpus absent")
@pytest.mark.serial
@pytest.mark.xdist_group("serial")
def test_full_corpus_golden_byte_parity_and_idempotence(tmp_path):
    destination = tmp_path / "cache-v2.db"
    report_path = tmp_path / "cache-v2.report.json"

    first = cache_convert.convert_database(
        LEGACY_DB,
        destination,
        report_path,
        require_sibling=False,
        batch_size=7,
    )

    assert first["status"] == "complete", first["failures"][:1]
    assert first["alpha_preflight"] == {
        "checked": 2531,
        "failed": 0,
        "fully_green": True,
        "runtime_s": first["alpha_preflight"]["runtime_s"],
    }
    assert first["tables"]["rr_input_states"]["converted"] == 878
    assert first["tables"]["rr_alphamelts_outputs"]["converted"] == 878
    assert first["tables"]["rr_vaporock_outputs"]["converted"] == 716
    assert first["tables"]["rr_sulfsat_outputs"]["converted"] == 75
    assert first["tables"]["rr_input_states"]["skipped"] == 1653
    assert first["tables"]["rr_input_states"]["rejected"] == 0
    assert first["destination_counts"]["rr_input_states"] == 878
    assert first["destination_counts"]["rr_vaporock_outputs"] == 716
    assert first["destination_counts"]["rr_sulfsat_outputs"] == 75
    assert first["row_count_reconciliation"] == {
        table: {
            "expected": expected,
            "actual": expected,
            "match": True,
        }
        for table, expected in cache_convert.EXPECTED_COUNTS.items()
        if table != "source"
    }
    assert first["failures"] == []
    with sqlite3.connect(destination) as connection:
        assert connection.execute(
            "SELECT count(*) FROM rr_conversion_quarantine"
        ).fetchone()[0] == 0
    assert first["tables"]["rr_input_states"]["parity_failed"] == 0
    assert len(first["parity_rows"]) == 2531
    assert all(
        row["key_byte_equal"] and row["payload_byte_equal"]
        for row in first["parity_rows"]
    )

    second = cache_convert.convert_database(
        LEGACY_DB,
        destination,
        report_path,
        require_sibling=False,
        batch_size=7,
    )

    assert second["status"] == "complete", second["failures"][:1]
    assert second["tables"]["rr_input_states"]["converted"] == 0
    assert second["tables"]["rr_alphamelts_outputs"]["converted"] == 0
    assert second["tables"]["rr_input_states"]["skipped"] == 2531
    assert second["tables"]["rr_alphamelts_outputs"]["skipped"] == 2531
    assert second["tables"]["rr_vaporock_outputs"]["skipped"] == 2126
    assert second["tables"]["rr_sulfsat_outputs"]["skipped"] == 105
    assert second["destination_counts"] == first["destination_counts"]
    assert second["row_count_reconciliation"] == first["row_count_reconciliation"]
    assert second["failures"] == []
    assert len(second["parity_rows"]) == 2531
