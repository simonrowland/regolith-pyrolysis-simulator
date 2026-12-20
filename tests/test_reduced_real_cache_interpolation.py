from __future__ import annotations

import copy
import hashlib
import json
import math
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

import simulator.interpolation_uncertainty as iu
import simulator.reduced_real_cache_interpolation as rci
import simulator.reduced_real_determinism as rrd
from simulator.chemistry.kernel import ChemistryIntent
from simulator.melt_backend.base import EquilibriumResult
from simulator.reduced_real_determinism import (
    PT0DeterminismStore,
    PT1PersistentEquilibriumStore,
    canonical_json_bytes,
    canonical_physics_bucket_key_from_replay_key,
)
from tests.test_reduced_real_pt0_determinism import (
    _CountingSilicateEquilibriumProvider,
    _alphamelts_silicate_equilibrium_key,
    _c3a_ladder_key,
    _lookup_c3a_payload,
    _put_c3a_payload,
    _store_raw_replay_payload,
    _silicate_equilibrium_key,
)


def test_composition_distance_keeps_base_compensated_sum_rounding() -> None:
    distance = rci._euclidean_distance(
        [0.0] * 9,
        [1.0, *([2.0**-27] * 8)],
    )

    assert distance.hex() == "0x1.0000000000001p+0"


def test_interpolation_and_ladder_reject_non_string_control_names() -> None:
    key = _interpolation_key(
        "non-string-control",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    key["controls"][7] = 1.0

    assert rrd._replay_key_control_shape(key) == (None, "controls")
    assert rci.interpolation_key_domain_violation(key) == "controls"
    refusal = rrd._ladder_indexability(key)
    assert isinstance(refusal, rrd.UncacheableKey)
    assert refusal.field == "controls"
    assert refusal.reason.endswith("for controls")


def _interpolation_key(
    label: str,
    *,
    feo_fraction: float,
    temperature_K: float,
    pO2_bar: float = 1.0e-6,
) -> dict:
    key = _c3a_ladder_key(
        label,
        feo_fraction=feo_fraction,
        temperature_K=temperature_K,
    )
    key["controls"]["pO2_bar"] = pO2_bar
    key["controls"]["pressure_bar"] = 0.01
    key["vapor_pressure_provider"] = {
        "resolved_provider_id": "builtin-vapor-pressure",
        "resolved_role": "authoritative",
        "authoritative_provider_id": "builtin-vapor-pressure",
        "fallback_provider_id": None,
        "fallback_allowed": False,
        "model": "BuiltinVaporPressureProvider",
        "mode": "BuiltinVaporPressureProvider",
        "engine_version": "test-v1",
    }
    return key


def _interpolation_payload(
    *,
    liquid_fraction: float,
    sio_pa: float,
    phases: list[str] | None = None,
    status: str = "ok",
) -> dict:
    return {
        "authority": {
            "schema": "reduced-real-authority-v1",
            "evidence_class": "melts",
            "backend_family": "alphamelts",
            "backend": {
                "backend_name": "AlphaMELTSBackend",
                "backend_class": "simulator.melt_backend.alphamelts.AlphaMELTSBackend",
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
        "equilibrium_result": {
            "status": status,
            "phases_present": phases or ["liquid"],
            "phase_masses_kg": {"liquid": liquid_fraction, "solid": 1.0 - liquid_fraction},
            "liquid_fraction": liquid_fraction,
            "diagnostics": {},
            "vapor_pressures_Pa": {"SiO": sio_pa, "O2": sio_pa * 0.1},
            "vapor_pressures_source": {"SiO": "exact", "O2": "exact"},
            "temperature_C": 1000.0,
            "pressure_bar": 0.01,
            "fO2_log": -9.0,
            "liquid_composition_wt_pct": {"SiO2": 45.0, "FeO": 10.0},
            "activity_coefficients": {"SiO2": 1.0},
            "warnings": [],
        },
        "last_vapor_pressures_source": {},
        "last_vapor_pressure_diagnostic": {},
    }


def _put_interpolation_row(
    db_path: Path,
    key: dict,
    *,
    liquid_fraction: float,
    sio_pa: float,
    phases: list[str] | None = None,
    status: str = "ok",
) -> None:
    payload = _interpolation_payload(
        liquid_fraction=liquid_fraction,
        sio_pa=sio_pa,
        phases=phases,
        status=status,
    )
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    rrd.PT1PersistentEquilibriumStore(db_path).put(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=hashlib.sha256(key_bytes).hexdigest(),
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
    )


@pytest.mark.parametrize(
    ("fixture", "field_path"),
    (
        ("interpolation", ("last_vapor_pressures_source",)),
        ("interpolation", ("last_vapor_pressure_diagnostic",)),
        ("interpolation", ("equilibrium_result", "diagnostics")),
        ("c3a", ("equilibrium_result", "vapor_pressures_Pa")),
        ("c3a", ("equilibrium_result", "warnings")),
        ("c3a", ("equilibrium_result", "vapor_pressures_source")),
        ("c3a", ("equilibrium_result", "phase_masses_kg")),
        ("c3a", ("equilibrium_result", "liquid_composition_wt_pct")),
        ("c3a", ("equilibrium_result", "activity_coefficients")),
    ),
    ids=(
        "last-vapor-source",
        "last-vapor-diagnostic",
        "result-diagnostics",
        "vapor-pressures",
        "warnings",
        "result-vapor-source",
        "phase-masses",
        "liquid-composition",
        "activity-coefficients",
    ),
)
def test_parent_shaped_missing_required_field_misses_and_is_replaceable(
    tmp_path: Path,
    fixture: str,
    field_path: tuple[str, ...],
) -> None:
    db_path = tmp_path / f"parent-shape-{fixture}-{field_path[-1]}.sqlite"
    label = f"parent-shape-{fixture}-{field_path[-1]}"
    if fixture == "interpolation":
        key = _interpolation_key(
            label,
            feo_fraction=0.20,
            temperature_K=1500.0,
        )

        def write_fixture() -> None:
            _put_interpolation_row(
                db_path,
                key,
                liquid_fraction=0.7,
                sio_pa=7.0,
            )
    else:
        key = _c3a_ladder_key(
            label,
            feo_fraction=0.20,
            temperature_K=1500.0,
        )

        def write_fixture() -> None:
            _put_c3a_payload(db_path, key, label)

    write_fixture()
    key_bytes = canonical_json_bytes(key)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    with sqlite3.connect(db_path) as conn:
        (payload_bytes,) = conn.execute(
            f"SELECT payload_bytes FROM {rrd.PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        payload = json.loads(bytes(payload_bytes))
        parent = payload
        for path_part in field_path[:-1]:
            parent = parent[path_part]
        parent.pop(field_path[-1])
        mutated_bytes = rrd._payload_integrity_bytes(payload)
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET payload_bytes = ?, payload_sha256 = ? WHERE key_hash = ?",
            (mutated_bytes, rrd._sha256(mutated_bytes), key_hash),
        )

    store = PT1PersistentEquilibriumStore(db_path)
    assert store.get(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    ) is None

    write_fixture()
    assert store.get(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    ) is not None


@pytest.mark.parametrize(
    ("column", "corrupt_value"),
    (
        ("physics_bucket_sha256", "0" * 64),
        ("physics_bucket_h40_distance", -1.0),
    ),
    ids=("bucket-hash", "h40-distance"),
)
def test_pt1_replacement_rejects_corrupt_retained_indexes(
    tmp_path: Path,
    column: str,
    corrupt_value: object,
) -> None:
    db_path = tmp_path / f"retained-index-{column}.sqlite"
    key = _interpolation_key(
        "retained-index-corruption",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    _put_interpolation_row(db_path, key, liquid_fraction=0.7, sio_pa=7.0)
    key_bytes = canonical_json_bytes(key)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    with sqlite3.connect(db_path) as conn:
        (original_payload_bytes,) = conn.execute(
            f"SELECT payload_bytes FROM {rrd.PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            f"SET {column} = ?, payload_codec_version = 0 WHERE key_hash = ?",
            (corrupt_value, key_hash),
        )

    replacement_payload = _interpolation_payload(liquid_fraction=0.8, sio_pa=8.0)
    replacement_bytes = canonical_json_bytes(replacement_payload)
    with pytest.raises(rrd.PT1PersistentStoreCorrupt):
        PT1PersistentEquilibriumStore(db_path).put(
            artifact="equilibrium_post_record",
            key=key,
            key_bytes=key_bytes,
            key_hash=key_hash,
            payload=replacement_payload,
            payload_bytes=replacement_bytes,
            payload_hash=hashlib.sha256(replacement_bytes).hexdigest(),
        )

    with sqlite3.connect(db_path) as conn:
        (stored_payload_bytes,) = conn.execute(
            f"SELECT payload_bytes FROM {rrd.PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert bytes(stored_payload_bytes) == bytes(original_payload_bytes)


@pytest.mark.parametrize(
    ("column", "corrupt_value"),
    (
        ("replay_scope_sha256", "0" * 64),
        ("physics_key_bytes", sqlite3.Binary(b"{}")),
    ),
    ids=("replay-scope", "physics-bucket-bytes"),
)
def test_pt1_replacement_checks_nonnull_partial_indexes_without_schema_stamp(
    tmp_path: Path,
    column: str,
    corrupt_value: object,
) -> None:
    db_path = tmp_path / f"partial-retained-index-{column}.sqlite"
    key = _interpolation_key(
        "partial-retained-index-corruption",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    _put_interpolation_row(db_path, key, liquid_fraction=0.7, sio_pa=7.0)
    key_bytes = canonical_json_bytes(key)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    with sqlite3.connect(db_path) as conn:
        (original_payload_bytes,) = conn.execute(
            f"SELECT payload_bytes FROM {rrd.PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            f"SET physics_bucket_schema_version = NULL, {column} = ?, "
            "payload_codec_version = 0 WHERE key_hash = ?",
            (corrupt_value, key_hash),
        )

    replacement_payload = _interpolation_payload(liquid_fraction=0.8, sio_pa=8.0)
    replacement_bytes = canonical_json_bytes(replacement_payload)
    with pytest.raises(rrd.PT1PersistentStoreCorrupt):
        PT1PersistentEquilibriumStore(db_path).put(
            artifact="equilibrium_post_record",
            key=key,
            key_bytes=key_bytes,
            key_hash=key_hash,
            payload=replacement_payload,
            payload_bytes=replacement_bytes,
            payload_hash=hashlib.sha256(replacement_bytes).hexdigest(),
        )

    with sqlite3.connect(db_path) as conn:
        (stored_payload_bytes,) = conn.execute(
            f"SELECT payload_bytes FROM {rrd.PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert bytes(stored_payload_bytes) == bytes(original_payload_bytes)


def test_pt1_source_copy_rejects_wrong_bucket_hash_without_schema_stamp(
    tmp_path: Path,
) -> None:
    source = tmp_path / "null-bucket-schema-source.sqlite"
    target = tmp_path / "null-bucket-schema-target.sqlite"
    key = _interpolation_key(
        "null-bucket-schema-source",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    _put_interpolation_row(source, key, liquid_fraction=0.7, sio_pa=7.0)
    with sqlite3.connect(source) as conn:
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET physics_bucket_schema_version = NULL, "
            "physics_bucket_sha256 = ?",
            ("0" * 64,),
        )

    PT1PersistentEquilibriumStore(target)
    with pytest.raises(rrd.PT1PersistentStoreCorrupt):
        rrd._copy_pt1_equilibrium_rows(
            (source,),
            target,
            require_capture_epoch_match=False,
        )

    with sqlite3.connect(target) as conn:
        (target_rows,) = conn.execute(
            f"SELECT COUNT(*) FROM {rrd.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert target_rows == 0


def test_pt1_put_writes_missing_authority_shape_then_reader_misses(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "missing-authority-shape.sqlite"
    key = _interpolation_key(
        "missing-authority-shape",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    payload = _interpolation_payload(liquid_fraction=0.7, sio_pa=7.0)
    payload.pop("authority")
    key_bytes = canonical_json_bytes(key)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    payload_bytes = canonical_json_bytes(payload)

    PT1PersistentEquilibriumStore(db_path).put(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
    )

    assert PT1PersistentEquilibriumStore(db_path).get(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    ) is None


def test_pt1_neighbor_skips_foreign_authority_but_raises_on_invalid_schema(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "neighbor-authority.sqlite"
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    low = _interpolation_key("low", feo_fraction=0.20, temperature_K=1490.0)
    high = _interpolation_key("high", feo_fraction=0.20, temperature_K=1510.0)
    foreign = _interpolation_key("foreign", feo_fraction=0.20, temperature_K=1499.0)
    _put_interpolation_row(db_path, low, liquid_fraction=0.7, sio_pa=7.0)
    _put_interpolation_row(db_path, high, liquid_fraction=0.71, sio_pa=7.05)
    _put_interpolation_row(db_path, foreign, liquid_fraction=0.7, sio_pa=7.0)
    payload = _interpolation_payload(liquid_fraction=0.7, sio_pa=7.0)
    payload["authority"]["backend_family"] = "thermoengine"
    payload["authority"]["backend"] = {
        "backend_name": "ThermoEngineBackend",
        "backend_class": "simulator.melt_backend.thermoengine.ThermoEngineBackend",
    }
    store = PT1PersistentEquilibriumStore(db_path)

    def scan():
        data = canonical_json_bytes(payload)
        key_hash = hashlib.sha256(canonical_json_bytes(foreign)).hexdigest()
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
                "SET payload_bytes = ?, payload_sha256 = ? WHERE key_hash = ?",
                (data, hashlib.sha256(data).hexdigest(), key_hash),
            )
        return store._list_interpolation_candidates(
            artifact="equilibrium_post_record",
            replay_scope_sha256=rci.replay_scope_for_interpolation(query),
            query_key=query,
        )

    candidates = scan()
    assert len(candidates) == 2
    assert rci.attempt_cached_interpolation(query, candidates) is not None
    payload["authority"]["schema"] = "invalid-schema"
    with pytest.raises(rrd.PT1PersistentStoreCorrupt, match="reduced-real-authority-v1"):
        scan()


def test_pt1_invalid_stored_authority_schema_is_loud_and_not_replaceable(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "invalid-authority-schema.sqlite"
    key = _interpolation_key(
        "invalid-authority-schema",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    _put_interpolation_row(db_path, key, liquid_fraction=0.7, sio_pa=7.0)
    key_bytes = canonical_json_bytes(key)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    with sqlite3.connect(db_path) as conn:
        (stored_payload_bytes,) = conn.execute(
            f"SELECT payload_bytes FROM {rrd.PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        payload = json.loads(bytes(stored_payload_bytes))
        payload["authority"]["schema"] = "invalid-schema"
        payload_bytes = canonical_json_bytes(payload)
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET payload_bytes = ?, payload_sha256 = ? WHERE key_hash = ?",
            (payload_bytes, hashlib.sha256(payload_bytes).hexdigest(), key_hash),
        )
    invalid_payload_row = (payload_bytes, hashlib.sha256(payload_bytes).hexdigest())

    store = PT1PersistentEquilibriumStore(db_path)
    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="reduced-real-authority-v1",
    ):
        store.get(
            artifact="equilibrium_post_record",
            key=key,
            key_bytes=key_bytes,
            key_hash=key_hash,
        )

    current_payload = _interpolation_payload(
        liquid_fraction=0.7,
        sio_pa=7.0,
    )
    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="reduced-real-authority-v1",
    ):
        PT0DeterminismStore("capture", db_path=db_path)._store(
            "equilibrium_post_record",
            key,
            current_payload,
            law_disclosures=[],
        )
    with sqlite3.connect(db_path) as conn:
        stored_payload_row = conn.execute(
            f"SELECT payload_bytes, payload_sha256 "
            f"FROM {rrd.PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert stored_payload_row == invalid_payload_row


def test_pt0_invalid_authority_schema_is_loud_and_not_replaceable() -> None:
    artifact = "equilibrium_post_record"
    key = _interpolation_key(
        "pt0-invalid-authority",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    payload = _interpolation_payload(liquid_fraction=0.7, sio_pa=7.0)
    store = PT0DeterminismStore("capture")
    store._store(artifact, key, payload, law_disclosures=[])
    key_hash = hashlib.sha256(canonical_json_bytes(key)).hexdigest()
    entry = store._entries[key_hash]
    entry["payload"]["authority"]["schema"] = "invalid-schema"
    entry["payload_hash"] = rrd._sha256(canonical_json_bytes(entry["payload"]))
    invalid_payload = copy.deepcopy(entry["payload"])
    invalid_payload_hash = entry["payload_hash"]

    with pytest.raises(
        rrd.PT0CacheCollision,
        match="reduced-real-authority-v1",
    ):
        store._lookup(artifact, key)

    with pytest.raises(
        rrd.PT0CacheCollision,
        match="reduced-real-authority-v1",
    ):
        store._store(artifact, key, payload, law_disclosures=[])
    assert store._entries[key_hash]["payload"] == invalid_payload
    assert store._entries[key_hash]["payload_hash"] == invalid_payload_hash


@pytest.mark.parametrize(
    "warnings",
    (7, ["ok", 7]),
    ids=("non-list", "mixed-list"),
)
@pytest.mark.parametrize(
    "reader_path",
    ("exact", "bucket", "ladder", "interpolation"),
)
def test_pt1_invalid_authority_schema_waits_for_warnings_decode(
    tmp_path: Path,
    warnings: object,
    reader_path: str,
) -> None:
    db_path = tmp_path / "invalid-authority-schema-after-warnings.sqlite"
    key = _interpolation_key(
        "invalid-authority-schema-after-warnings",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    _put_interpolation_row(db_path, key, liquid_fraction=0.7, sio_pa=7.0)
    key_bytes = canonical_json_bytes(key)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    with sqlite3.connect(db_path) as conn:
        (stored_payload_bytes,) = conn.execute(
            f"SELECT payload_bytes FROM {rrd.PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        payload = json.loads(bytes(stored_payload_bytes))
        payload["equilibrium_result"]["warnings"] = warnings
        payload["authority"]["schema"] = "invalid-schema"
        payload_bytes = canonical_json_bytes(payload)
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET payload_bytes = ?, payload_sha256 = ? WHERE key_hash = ?",
            (payload_bytes, hashlib.sha256(payload_bytes).hexdigest(), key_hash),
        )

    store = PT1PersistentEquilibriumStore(db_path)
    if reader_path == "exact":
        assert store.get(
            artifact="equilibrium_post_record",
            key=key,
            key_bytes=key_bytes,
            key_hash=key_hash,
        ) is None
    elif reader_path == "bucket":
        bucket_key = canonical_physics_bucket_key_from_replay_key(key)
        bucket_bytes = canonical_json_bytes(bucket_key)
        assert store.get_by_physics_bucket(
            artifact="equilibrium_post_record",
            physics_bucket_key=bucket_key,
            physics_bucket_bytes=bucket_bytes,
            physics_bucket_hash=rrd._sha256(bucket_bytes),
            query_key=key,
        ) is None
    elif reader_path == "ladder":
        rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
        rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
            key,
            rung_tag,
        )
        assert store.get_by_physics_ladder_bucket(
            artifact="equilibrium_post_record",
            rung_tag=rung_tag,
            rung_key=rung_key,
            rung_hash=rrd._sha256(canonical_json_bytes(rung_key)),
            query_key=key,
        ) is None
    else:
        assert store._list_interpolation_candidates(
            artifact="equilibrium_post_record",
            replay_scope_sha256=rci.replay_scope_for_interpolation(key),
            query_key=key,
        ) == []


def test_bucket_lookup_rejects_unindexable_bucket_key_before_connect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = _interpolation_key(
        "unindexable-bucket-key",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    bucket_hash = hashlib.sha256(bucket_bytes).hexdigest()
    store = PT1PersistentEquilibriumStore(tmp_path / "no-bucket-read.sqlite")
    bad_query = copy.deepcopy(key)
    bad_query["controls"]["T_K"] = 5e-324
    connect_calls = 0

    def unexpected_connect():
        nonlocal connect_calls
        connect_calls += 1
        pytest.fail("unindexable physics bucket key must miss before SQLite")

    monkeypatch.setattr(store, "_connect", unexpected_connect)
    assert store.get_by_physics_bucket(
        artifact="equilibrium_post_record",
        physics_bucket_key=bucket_key,
        physics_bucket_bytes=bucket_bytes,
        physics_bucket_hash=bucket_hash,
        query_key=bad_query,
    ) is None
    assert connect_calls == 0


def test_bucket_lookup_hits_with_projected_optional_none_controls(
    tmp_path: Path,
) -> None:
    key = _interpolation_key(
        "projected-optional-controls",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    key["controls"].pop("pressure_bar")
    key["controls"].pop("log_fO2", None)
    db_path = tmp_path / "projected-optional-controls.sqlite"
    _put_interpolation_row(
        db_path,
        key,
        liquid_fraction=0.7,
        sio_pa=7.0,
    )

    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_controls = bucket_key["physics_bucket"]["controls"]
    assert bucket_controls["pressure_bar"] is None
    assert bucket_controls["log_fO2"] is None
    bucket_bytes = canonical_json_bytes(bucket_key)

    assert PT1PersistentEquilibriumStore(db_path).get_by_physics_bucket(
        artifact="equilibrium_post_record",
        physics_bucket_key=bucket_key,
        physics_bucket_bytes=bucket_bytes,
        physics_bucket_hash=hashlib.sha256(bucket_bytes).hexdigest(),
        query_key=key,
    ) is not None


def test_ladder_lookup_hits_with_projected_optional_none_controls(
    tmp_path: Path,
) -> None:
    key = _interpolation_key(
        "projected-optional-ladder-controls",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    key["controls"].pop("pressure_bar")
    key["controls"].pop("log_fO2", None)
    db_path = tmp_path / "projected-optional-ladder-controls.sqlite"
    _put_interpolation_row(
        db_path,
        key,
        liquid_fraction=0.7,
        sio_pa=7.0,
    )

    rung_tag = rrd.PHYSICS_BUCKET_CONTROL_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    rung_bytes = canonical_json_bytes(rung_key)

    assert PT1PersistentEquilibriumStore(db_path).get_by_physics_ladder_bucket(
        artifact="equilibrium_post_record",
        rung_tag=rung_tag,
        rung_key=rung_key,
        rung_hash=hashlib.sha256(rung_bytes).hexdigest(),
        query_key=key,
    ) is not None


@pytest.mark.parametrize(
    "omitted_control",
    ("T_K", "pressure_bar", "log_fO2", "pO2_bar"),
)
def test_each_absent_optional_control_hits_bucket_and_ladder_projection(
    tmp_path: Path,
    omitted_control: str,
) -> None:
    key = _interpolation_key(
        f"projected-optional-control-{omitted_control}",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    key["controls"].pop(omitted_control, None)
    db_path = tmp_path / f"projected-optional-control-{omitted_control}.sqlite"
    _put_interpolation_row(
        db_path,
        key,
        liquid_fraction=0.7,
        sio_pa=7.0,
    )

    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    bucket_controls = bucket_key["physics_bucket"]["controls"]
    assert bucket_controls[omitted_control] is None
    store = PT1PersistentEquilibriumStore(db_path)
    assert store.get_by_physics_bucket(
        artifact="equilibrium_post_record",
        physics_bucket_key=bucket_key,
        physics_bucket_bytes=bucket_bytes,
        physics_bucket_hash=hashlib.sha256(bucket_bytes).hexdigest(),
        query_key=key,
    ) is not None

    rung_tag = rrd.PHYSICS_BUCKET_CONTROL_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    rung_bytes = canonical_json_bytes(rung_key)
    assert rung_key["physics_bucket"]["controls"][omitted_control] is None
    ladder_hit = store.get_by_physics_ladder_bucket(
        artifact="equilibrium_post_record",
        rung_tag=rung_tag,
        rung_key=rung_key,
        rung_hash=hashlib.sha256(rung_bytes).hexdigest(),
        query_key=key,
    )
    if omitted_control == "pO2_bar":
        assert ladder_hit is None
        budget = rrd.physics_control_rung_error_budget(key, key, rung_tag)
        assert budget["accepted"] is False
        assert budget["refusal_reason"] == "pO2_missing_or_nonpositive"
        assert budget["relative_error"] == float("inf")
    else:
        assert ladder_hit is not None


def test_ladder_lookup_rejects_unindexable_rung_before_connect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = _interpolation_key(
        "unindexable-ladder-rung",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    bad_query = copy.deepcopy(key)
    bad_query["composition_mol_fraction"] = [["FeO", 5e-324], ["SiO2", 0.8]]
    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    rung_bytes = canonical_json_bytes(rung_key)
    store = PT1PersistentEquilibriumStore(tmp_path / "no-ladder-read.sqlite")
    connect_calls = 0

    def unexpected_connect():
        nonlocal connect_calls
        connect_calls += 1
        pytest.fail("unindexable ladder rung must miss before SQLite")

    monkeypatch.setattr(store, "_connect", unexpected_connect)
    assert store.get_by_physics_ladder_bucket(
        artifact="equilibrium_post_record",
        rung_tag=rung_tag,
        rung_key=rung_key,
        rung_hash=hashlib.sha256(rung_bytes).hexdigest(),
        query_key=bad_query,
    ) is None
    assert connect_calls == 0


def test_partial_pt1_layout_validates_only_the_indexes_each_reader_uses(
    tmp_path: Path,
) -> None:
    key = _interpolation_key(
        "partial-ladder-indexes",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    db_path = tmp_path / "partial-ladder-indexes.sqlite"
    _put_interpolation_row(db_path, key, liquid_fraction=0.7, sio_pa=7.0)
    with sqlite3.connect(db_path) as conn:
        for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS:
            conn.execute(
                f"DROP INDEX IF EXISTS idx_{rrd.PT1_EQUILIBRIUM_TABLE}_{rung_tag}"
            )
            for column in (
                rrd._physics_ladder_hash_column(rung_tag),
                rrd._physics_ladder_distance_column(rung_tag),
            ):
                conn.execute(
                    f"ALTER TABLE {rrd.PT1_EQUILIBRIUM_TABLE} "
                    f"DROP COLUMN {column}"
                )

    key_bytes = canonical_json_bytes(key)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    store = PT1PersistentEquilibriumStore(db_path)
    with store._connect() as conn:
        store._initialize(conn)
        full_row = conn.execute(
            f"SELECT * FROM {rrd.PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert full_row is not None
    assert store._entry_from_row(
        full_row,
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    ) is not None
    assert store.get(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    ) is not None

    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    bucket_hash = hashlib.sha256(bucket_bytes).hexdigest()
    assert store.get_by_physics_bucket(
        artifact="equilibrium_post_record",
        physics_bucket_key=bucket_key,
        physics_bucket_bytes=bucket_bytes,
        physics_bucket_hash=bucket_hash,
        query_key=key,
    ) is not None
    assert len(
        store._list_interpolation_candidates(
            artifact="equilibrium_post_record",
            replay_scope_sha256=rci.replay_scope_for_interpolation(key),
            query_key=key,
        )
    ) == 1

    rung_tag = "h40"
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    rung_hash = hashlib.sha256(canonical_json_bytes(rung_key)).hexdigest()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            f"SET {rrd._physics_ladder_hash_column(rung_tag)} = ? "
            "WHERE key_hash = ?",
            (rung_hash, key_hash),
        )

    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="h40 distance is invalid",
    ):
        store.get_by_physics_ladder_bucket(
            artifact="equilibrium_post_record",
            rung_tag=rung_tag,
            rung_key=rung_key,
            rung_hash=rung_hash,
            query_key=key,
        )


def test_pt1_exact_lookup_rejects_legacy_stamp_on_current_layout(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "current-layout-with-legacy-stamp.sqlite"
    key = _interpolation_key(
        "legacy-stamp-on-current-layout",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    _put_interpolation_row(
        db_path,
        key,
        liquid_fraction=0.7,
        sio_pa=7.0,
    )
    key_bytes = canonical_json_bytes(key)
    key_hash = hashlib.sha256(key_bytes).hexdigest()

    with sqlite3.connect(db_path) as conn:
        (original_stamp,) = conn.execute(
            f"SELECT store_schema_version FROM {rrd.PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        assert original_stamp == rrd.PT1_STORE_SCHEMA_VERSION
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = ? WHERE key_hash = ?",
            ("pt1", key_hash),
        )

    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="store schema version drift",
    ):
        PT1PersistentEquilibriumStore(db_path).get(
            artifact="equilibrium_post_record",
            key=key,
            key_bytes=key_bytes,
            key_hash=key_hash,
        )


def _candidate(key: dict, payload: dict, *, label: str | None = None) -> dict:
    candidate = {
        "key": key,
        "key_hash": hashlib.sha256(canonical_json_bytes(key)).hexdigest(),
        "payload": payload,
    }
    if label is not None:
        candidate["label"] = label
    return candidate


def test_greedy_nn_prefers_along_trajectory_neighbors() -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    same_comp_far = _interpolation_key("same-far", feo_fraction=0.20, temperature_K=1700.0)
    same_comp_near = _interpolation_key("same-near", feo_fraction=0.20, temperature_K=1510.0)
    diff_comp_near = _interpolation_key("diff-near", feo_fraction=0.21, temperature_K=1505.0)
    candidates = [
        _candidate(
            same_comp_far,
            _interpolation_payload(liquid_fraction=0.8, sio_pa=8.0),
            label="same-far",
        ),
        _candidate(
            diff_comp_near,
            _interpolation_payload(liquid_fraction=0.8, sio_pa=8.0),
            label="diff-near",
        ),
        _candidate(
            same_comp_near,
            _interpolation_payload(liquid_fraction=0.8, sio_pa=8.0),
            label="same-near",
        ),
    ]
    neighbors = rci.greedy_nearest_neighbors(
        query,
        candidates,
        k=2,
        max_distance=10.0,
    )
    assert [neighbor["label"] for neighbor in neighbors] == ["same-near", "same-far"]


def test_standardized_distance_retains_current_numeric_output() -> None:
    assert rci._standardized_distance([2.0, 4.0], [3.0, 6.0]) == (
        0.7071067811865476
    )


def test_standardized_distance_keeps_each_base_squaring_expression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate = -7.970971849244846e-80
    for _ in range(8):
        left = candidate * 1.0e-9
        delta = left / 1.0e-9
        if delta**2 != delta * delta:
            break
        candidate = math.nextafter(candidate, math.inf)
    else:
        pytest.fail("the short delta search found no pow/multiply rounding edge")

    sqrt = math.sqrt
    observed: list[float] = []

    with monkeypatch.context() as patch:
        patch.setattr(
            rci.math,
            "sqrt",
            lambda value: (observed.append(value), sqrt(value))[1],
        )
        assert rci._standardized_distance([left], [0.0]) == sqrt(delta * delta)
    assert observed == [delta * delta]

    observed.clear()
    with monkeypatch.context() as patch:
        patch.setattr(
            iu.math,
            "sqrt",
            lambda value: (observed.append(value), sqrt(value))[1],
        )
        assert iu._standardized_distance([left], [0.0]) == sqrt(delta**2)
    assert observed == [delta**2]


def test_greedy_nn_rejects_extreme_candidate_controls_before_distance_math() -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    candidate_key = _interpolation_key(
        "extreme", feo_fraction=0.20, temperature_K=1.0e160
    )
    candidate = _candidate(
        candidate_key,
        _interpolation_payload(liquid_fraction=0.8, sio_pa=8.0),
    )

    assert rci.interpolation_key_domain_violation(candidate_key) is None
    neighbors = rci.greedy_nearest_neighbors(
        query,
        [candidate],
        max_distance=float("inf"),
    )
    assert neighbors == []
    uncertainty = rci.build_interpolation_uncertainty_vector(query, [candidate])
    component = uncertainty["components"]["cache_distance"]
    assert component["status"] == "available"
    assert component["max_neighbor_distance"] == math.inf
    assert component["mean_neighbor_distance"] == math.inf


@pytest.mark.parametrize("query_temperature", ("missing", "none"))
def test_greedy_nn_preserves_missing_temperature_ranking(
    query_temperature: str,
) -> None:
    query = _interpolation_key(
        "temperature-query",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    if query_temperature == "missing":
        query["controls"].pop("T_K")
    else:
        query["controls"]["T_K"] = None

    candidates = []
    for label, temperature in (
        ("missing", "missing"),
        ("none", None),
        ("present", 1500.0),
    ):
        key = _interpolation_key(
            label,
            feo_fraction=0.20,
            temperature_K=1500.0,
        )
        if temperature == "missing":
            key["controls"].pop("T_K")
        else:
            key["controls"]["T_K"] = temperature
        candidates.append(
            _candidate(
                key,
                _interpolation_payload(liquid_fraction=0.8, sio_pa=8.0),
                label=label,
            )
        )

    assert rci.interpolation_key_domain_violation(query) is None
    assert all(
        rci.interpolation_key_domain_violation(candidate["key"]) is None
        for candidate in candidates
    )
    neighbors = rci.greedy_nearest_neighbors(
        query,
        candidates,
        k=3,
        max_distance=math.inf,
    )

    zero_temperature_hashes = sorted(
        candidate["key_hash"]
        for candidate in candidates
        if candidate["label"] in {"missing", "none"}
    )
    present_hash = next(
        candidate["key_hash"]
        for candidate in candidates
        if candidate["label"] == "present"
    )
    assert [neighbor["key_hash"] for neighbor in neighbors[:2]] == (
        zero_temperature_hashes
    )
    assert [neighbor["key_hash"] for neighbor in neighbors] == [
        *zero_temperature_hashes,
        present_hash,
    ]


@pytest.mark.parametrize("query_pressure", (None, 0.0), ids=("none", "zero"))
def test_greedy_nn_matches_green_for_missing_pressure_coordinates(
    query_pressure: float | None,
) -> None:
    query = _interpolation_key(
        "pressure-query",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    query["controls"].pop("T_K")
    query["controls"]["pressure_bar"] = query_pressure

    candidates = []
    for label, pressure in (
        ("missing", "missing"),
        ("none", None),
        ("zero", 0.0),
        ("one", 1.0),
    ):
        key = _interpolation_key(
            label,
            feo_fraction=0.20,
            temperature_K=1500.0,
        )
        key["controls"].pop("T_K")
        if pressure == "missing":
            key["controls"].pop("pressure_bar")
        else:
            key["controls"]["pressure_bar"] = pressure
        candidates.append(
            _candidate(
                key,
                _interpolation_payload(liquid_fraction=0.8, sio_pa=8.0),
                label=label,
            )
        )

    neighbors = rci.greedy_nearest_neighbors(
        query,
        candidates,
        k=4,
        max_distance=math.inf,
    )
    labels = [neighbor["label"] for neighbor in neighbors]
    assert len(labels) == 4
    if query_pressure is None:
        assert set(labels) == {"missing", "none", "zero", "one"}
    else:
        assert labels[-1] == "one"
        assert set(labels[:-1]) == {"missing", "none", "zero"}


def test_greedy_nn_matches_green_for_omitted_and_empty_controls() -> None:
    query = _interpolation_key(
        "no-controls-query",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    query.pop("controls")
    empty_controls = _interpolation_key(
        "empty-controls",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    empty_controls["controls"] = {}
    nonzero_temperature = _interpolation_key(
        "nonzero-temperature",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    nonzero_temperature["controls"] = {"T_K": 100.0}
    candidates = [
        _candidate(
            empty_controls,
            _interpolation_payload(liquid_fraction=0.8, sio_pa=8.0),
            label="empty",
        ),
        _candidate(
            nonzero_temperature,
            _interpolation_payload(liquid_fraction=0.8, sio_pa=8.0),
            label="nonzero",
        ),
    ]

    neighbors = rci.greedy_nearest_neighbors(
        query,
        candidates,
        k=2,
        max_distance=math.inf,
    )

    assert [neighbor["label"] for neighbor in neighbors] == ["empty", "nonzero"]


@pytest.mark.parametrize("codec_version", (None, 0), ids=("null", "stale"))
@pytest.mark.parametrize(
    "reader_path",
    ("exact", "bucket", "ladder", "interpolation"),
)
def test_strict_pt1_readers_skip_vapor_policy_for_stale_codec(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    codec_version: int | None,
    reader_path: str,
) -> None:
    artifact = "equilibrium_post_record"
    key = _interpolation_key(
        f"strict-stale-{reader_path}-{codec_version}",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    db_path = tmp_path / f"strict-stale-{reader_path}-{codec_version}.sqlite"
    _put_interpolation_row(db_path, key, liquid_fraction=0.7, sio_pa=7.0)
    key_bytes = canonical_json_bytes(key)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    payload_bytes = rrd.canonical_json_bytes(None)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET payload_bytes = ?, payload_sha256 = ?, "
            "payload_codec_version = ? WHERE key_hash = ?",
            (
                sqlite3.Binary(payload_bytes),
                rrd._sha256(payload_bytes),
                codec_version,
                key_hash,
            ),
        )

    def unexpected_policy(**_kwargs) -> None:
        pytest.fail("stale codec row reached strict vapor policy")

    monkeypatch.setattr(rrd, "assert_strict_vapor_pt1_row", unexpected_policy)
    store = rrd.PT1PersistentEquilibriumStore(
        db_path,
        strict_vapor_gate=True,
    )
    if reader_path == "exact":
        result = store.get(
            artifact=artifact,
            key=key,
            key_bytes=key_bytes,
            key_hash=key_hash,
        )
        assert result is None
    elif reader_path == "bucket":
        bucket_key = canonical_physics_bucket_key_from_replay_key(key)
        bucket_bytes = canonical_json_bytes(bucket_key)
        result = store.get_by_physics_bucket(
            artifact=artifact,
            physics_bucket_key=bucket_key,
            physics_bucket_bytes=bucket_bytes,
            physics_bucket_hash=rrd._sha256(bucket_bytes),
            query_key=key,
        )
        assert result is None
    elif reader_path == "ladder":
        rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
        rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
            key,
            rung_tag,
        )
        result = store.get_by_physics_ladder_bucket(
            artifact=artifact,
            rung_tag=rung_tag,
            rung_key=rung_key,
            rung_hash=rrd._sha256(canonical_json_bytes(rung_key)),
            query_key=key,
        )
        assert result is None
    else:
        candidates = store._list_interpolation_candidates(
            artifact=artifact,
            replay_scope_sha256=rci.replay_scope_for_interpolation(key),
            query_key=key,
        )
        assert candidates == []


def test_exact_only_row_stays_valid_and_is_skipped_for_temperature_interpolation(
    tmp_path: Path,
) -> None:
    artifact = "equilibrium_post_record"
    exact_key = _interpolation_key(
        "exact-only",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    exact_key.pop("controls")
    payload = _interpolation_payload(liquid_fraction=0.8, sio_pa=8.0)
    db_path = tmp_path / "exact-only-interpolation.sqlite"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture._store(artifact, exact_key, payload, law_disclosures=[])

    exact_key_bytes = canonical_json_bytes(exact_key)
    persistent = capture.persistent_store
    assert persistent is not None
    assert persistent.get(
        artifact=artifact,
        key=exact_key,
        key_bytes=exact_key_bytes,
        key_hash=hashlib.sha256(exact_key_bytes).hexdigest(),
    ) is not None

    query_key = _interpolation_key(
        "temperature-query",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    candidates = persistent._list_interpolation_candidates(
        artifact=artifact,
        replay_scope_sha256=rci.replay_scope_for_interpolation(query_key),
        query_key=query_key,
    )
    assert len(candidates) == 1
    assert rci.greedy_nearest_neighbors(query_key, candidates) == []

    replay = PT0DeterminismStore("replay", db_path=db_path)
    assert replay._lookup_optional(
        artifact,
        query_key,
        physics_bucket_key=canonical_physics_bucket_key_from_replay_key(
            query_key
        ),
        return_decoded=True,
    ) is None


def test_greedy_nn_accepts_temperature_above_old_domain_cap(
    tmp_path: Path,
) -> None:
    query = _alphamelts_silicate_equilibrium_key()
    nearby = copy.deepcopy(query)
    query["controls"]["T_K"] = 12_000.0
    nearby["controls"]["T_K"] = 12_001.0
    query["controls"].update(pressure_bar=1_000_001.0, log_fO2=301.0)
    nearby["controls"].update(pressure_bar=1_000_001.0, log_fO2=301.0)
    assert any(
        float(component[1]) > 1.0
        for component in query["composition_mol_fraction"]
    )
    db_path = tmp_path / "above-old-temperature-cap.sqlite"
    _put_interpolation_row(
        db_path,
        nearby,
        liquid_fraction=0.8,
        sio_pa=8.0,
    )

    assert rci.interpolation_key_domain_violation(query) is None
    store = rrd.PT1PersistentEquilibriumStore(db_path)
    candidates = store._list_interpolation_candidates(
        artifact="equilibrium_post_record",
        replay_scope_sha256=rci.replay_scope_for_interpolation(query),
        query_key=query,
    )
    neighbors = rci.greedy_nearest_neighbors(query, candidates)
    assert len(neighbors) == 1
    assert neighbors[0]["key_hash"] == hashlib.sha256(
        canonical_json_bytes(nearby)
    ).hexdigest()

    replay = PT0DeterminismStore("replay", db_path=db_path)
    cached_payload = replay._lookup_optional(
        "equilibrium_post_record",
        query,
        physics_bucket_key=canonical_physics_bucket_key_from_replay_key(query),
    )
    assert cached_payload is not None
    assert replay.hits == 1


def test_subnormal_composition_is_not_a_ladder_neighbor_and_put_is_typed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = "equilibrium_post_record"
    key = _interpolation_key("subnormal", feo_fraction=0.20, temperature_K=1500.0)
    key["composition_mol_fraction"] = [["FeO", 5e-324], ["SiO2", 0.8]]
    payload = _interpolation_payload(liquid_fraction=0.8, sio_pa=8.0)
    assert rci.interpolation_key_domain_violation(key) is None

    memory_capture = PT0DeterminismStore("capture")
    with pytest.raises(rrd.UncacheableKey) as memory_error:
        memory_capture._store(artifact, key, payload, law_disclosures=[])
    assert memory_error.value.category == "invalid-input"
    assert memory_error.value.rung_tag == "h40"
    assert "composition_mol_fraction.FeO" in memory_error.value.reason

    db_path = tmp_path / "subnormal-composition-not-neighbor.sqlite"
    with pytest.raises(rrd.UncacheableKey) as pt1_error:
        _put_interpolation_row(
            db_path,
            key,
            liquid_fraction=0.8,
            sio_pa=8.0,
        )
    assert pt1_error.value.category == "invalid-input"
    assert pt1_error.value.rung_tag == "h40"
    assert "composition_mol_fraction.FeO" in pt1_error.value.reason

    source_key = copy.deepcopy(key)
    source_key["composition_mol_fraction"] = [["FeO", 0.2], ["SiO2", 0.8]]
    _put_interpolation_row(
        db_path,
        source_key,
        liquid_fraction=0.8,
        sio_pa=8.0,
    )
    persistent = rrd.PT1PersistentEquilibriumStore(db_path)
    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        source_key,
        rung_tag,
    )
    rung_hash = hashlib.sha256(canonical_json_bytes(rung_key)).hexdigest()
    assert math.isinf(
        rrd.physics_ladder_bucket_distance_from_replay_key(key, rung_tag)
    )
    bad_bucket_key = canonical_physics_bucket_key_from_replay_key(source_key)
    bad_bucket_key["physics_bucket"]["composition_mol_fraction"][0][1] = 5e-324
    bad_rung_key = copy.deepcopy(rung_key)
    bad_rung_key["physics_bucket"]["composition_mol_fraction"][0][1] = 5e-324

    def fail_if_read():
        pytest.fail("unindexable query reached the PT1 store")

    digest_before_read = hashlib.sha256(db_path.read_bytes()).hexdigest()
    monkeypatch.setattr(persistent, "_connect", fail_if_read)
    bad_bucket_bytes = canonical_json_bytes(bad_bucket_key)
    assert persistent.get_by_physics_bucket(
        artifact=artifact,
        physics_bucket_key=bad_bucket_key,
        physics_bucket_bytes=bad_bucket_bytes,
        physics_bucket_hash=rrd._sha256(bad_bucket_bytes),
    ) is None
    assert persistent.get_by_physics_ladder_bucket(
        artifact=artifact,
        rung_tag=rung_tag,
        rung_key=bad_rung_key,
        rung_hash=rung_hash,
    ) is None
    key_bytes = canonical_json_bytes(key)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    assert persistent._get_with_decoded(
        artifact=artifact,
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    ) is None

    replay = PT0DeterminismStore("replay", db_path=db_path)
    assert replay.persistent_store is not None
    monkeypatch.setattr(replay.persistent_store, "_connect", fail_if_read)
    assert replay._lookup_optional(artifact, key) is None
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == digest_before_read


def test_interpolation_refuses_dependency_vector_mismatch() -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    candidate_key = copy.deepcopy(query)
    candidate_key["model"]["model"] = "other-binding"
    candidate = _candidate(
        candidate_key,
        _interpolation_payload(liquid_fraction=0.7, sio_pa=7.0),
    )

    assert rci.greedy_nearest_neighbors(query, [candidate]) == []


def test_linear_interpolation_brackets_temperature() -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    low = _interpolation_key("low", feo_fraction=0.20, temperature_K=1400.0)
    high = _interpolation_key("high", feo_fraction=0.20, temperature_K=1600.0)
    neighbors = [
        _candidate(low, _interpolation_payload(liquid_fraction=0.7, sio_pa=7.0)),
        _candidate(high, _interpolation_payload(liquid_fraction=0.9, sio_pa=9.0)),
    ]
    weights = rci.barycentric_interpolation_weights(query, neighbors)
    assert weights is not None
    assert weights["mode"] == "along_trajectory_T"
    assert weights["weights"] == pytest.approx([0.5, 0.5], abs=1.0e-9)
    payload = rci.interpolate_equilibrium_payload(
        query,
        neighbors,
        weights=weights["weights"],
    )
    assert payload["equilibrium_result"]["liquid_fraction"] == pytest.approx(0.8)
    assert payload["equilibrium_result"]["vapor_pressures_Pa"]["SiO"] == pytest.approx(8.0)


def test_interpolation_reports_weighted_neighbor_operating_point() -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    query["controls"]["pressure_bar"] = 0.01
    query["controls"]["log_fO2"] = -12.0
    low_payload = _interpolation_payload(liquid_fraction=0.7, sio_pa=7.0)
    high_payload = _interpolation_payload(liquid_fraction=0.9, sio_pa=9.0)
    low_payload["equilibrium_result"]["temperature_C"] = 900.0
    low_payload["equilibrium_result"]["pressure_bar"] = 0.5
    low_payload["equilibrium_result"]["fO2_log"] = -8.0
    high_payload["equilibrium_result"]["temperature_C"] = 1100.0
    high_payload["equilibrium_result"]["pressure_bar"] = 1.5
    high_payload["equilibrium_result"]["fO2_log"] = -6.0
    neighbors = [
        _candidate(
            _interpolation_key("low", feo_fraction=0.20, temperature_K=1400.0),
            low_payload,
        ),
        _candidate(
            _interpolation_key("high", feo_fraction=0.20, temperature_K=1600.0),
            high_payload,
        ),
    ]

    payload = rci.interpolate_equilibrium_payload(
        query,
        neighbors,
        weights=[0.5, 0.5],
    )
    result = payload["equilibrium_result"]

    assert result["temperature_C"] == pytest.approx(1000.0)
    assert result["pressure_bar"] == pytest.approx(1.0)
    assert result["fO2_log"] == pytest.approx(-7.0)
    assert result["status"] == "out_of_domain"
    assert result["diagnostics"]["operating_point_clamped"] is True
    assert result["diagnostics"]["requested_fO2_log"] == -12.0
    assert result["diagnostics"]["solved_fO2_log"] == pytest.approx(-7.0)
    assert (
        result["diagnostics"]["authoritative_for_requested_conditions"]
        is False
    )


def test_validity_gate_refuses_phase_assemblage_mismatch() -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    neighbors = [
        _candidate(
            _interpolation_key("a", feo_fraction=0.20, temperature_K=1400.0),
            _interpolation_payload(liquid_fraction=0.8, sio_pa=7.0, phases=["liquid"]),
        ),
        _candidate(
            _interpolation_key("b", feo_fraction=0.20, temperature_K=1600.0),
            _interpolation_payload(liquid_fraction=0.8, sio_pa=9.0, phases=["liquid", "solid"]),
        ),
    ]
    gate = rci.interpolation_validity_gate(query, neighbors)
    assert gate["accepted"] is False
    assert gate["refusal_reason"] == "phase_assemblage_mismatch"


def test_validity_gate_refuses_phase_boundary_proximity() -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    neighbors = [
        _candidate(
            _interpolation_key("low", feo_fraction=0.20, temperature_K=1400.0),
            _interpolation_payload(liquid_fraction=0.01, sio_pa=7.0),
        ),
        _candidate(
            _interpolation_key("high", feo_fraction=0.20, temperature_K=1600.0),
            _interpolation_payload(liquid_fraction=0.8, sio_pa=9.0),
        ),
    ]
    gate = rci.interpolation_validity_gate(query, neighbors)
    assert gate["accepted"] is False
    assert gate["refusal_reason"] == "phase_boundary_proximity"


def test_validity_gate_refuses_solver_status_mismatch() -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    neighbors = [
        _candidate(
            _interpolation_key("ok", feo_fraction=0.20, temperature_K=1400.0),
            _interpolation_payload(liquid_fraction=0.8, sio_pa=7.0, status="ok"),
        ),
        _candidate(
            _interpolation_key("bad", feo_fraction=0.20, temperature_K=1600.0),
            _interpolation_payload(liquid_fraction=0.8, sio_pa=9.0, status="not_converged"),
        ),
    ]
    gate = rci.interpolation_validity_gate(query, neighbors)
    assert gate["accepted"] is False
    assert gate["refusal_reason"] == "solver_status_mismatch"


def test_validity_gate_refuses_held_out_disagreement() -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    neighbors = [
        _candidate(
            _interpolation_key("low", feo_fraction=0.20, temperature_K=1400.0),
            _interpolation_payload(liquid_fraction=0.5, sio_pa=1.0),
        ),
        _candidate(
            _interpolation_key("high", feo_fraction=0.20, temperature_K=1600.0),
            _interpolation_payload(liquid_fraction=0.5, sio_pa=100.0),
        ),
    ]
    gate = rci.interpolation_validity_gate(query, neighbors)
    assert gate["accepted"] is False
    assert gate["refusal_reason"] == "held_out_disagreement_exceeded"
    assert (
        gate["neighbor_disagreement"]["relative_error_max"]
        > rci.INTERPOLATION_HELD_OUT_DISAGREEMENT_THRESHOLD
    )


def test_validity_gate_refuses_po2_knee_region() -> None:
    query = _interpolation_key(
        "query",
        feo_fraction=0.20,
        temperature_K=1500.0,
        pO2_bar=1.0001e-9,
    )
    neighbors = [
        _candidate(
            _interpolation_key(
                "knee",
                feo_fraction=0.20,
                temperature_K=1400.0,
                pO2_bar=9.999e-10,
            ),
            _interpolation_payload(liquid_fraction=0.8, sio_pa=7.0),
        ),
        _candidate(
            _interpolation_key(
                "far",
                feo_fraction=0.20,
                temperature_K=1600.0,
                pO2_bar=1.0e-6,
            ),
            _interpolation_payload(liquid_fraction=0.8, sio_pa=9.0),
        ),
    ]
    gate = rci.interpolation_validity_gate(query, neighbors)
    assert gate["accepted"] is False
    assert gate["refusal_reason"] == "pO2_knee_crossing"


def test_anti_extrapolation_refuses_outside_hull() -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1800.0)
    neighbors = [
        _candidate(
            _interpolation_key("low", feo_fraction=0.20, temperature_K=1400.0),
            _interpolation_payload(liquid_fraction=0.8, sio_pa=7.0),
        ),
        _candidate(
            _interpolation_key("high", feo_fraction=0.20, temperature_K=1600.0),
            _interpolation_payload(liquid_fraction=0.8, sio_pa=9.0),
        ),
    ]
    assert rci.barycentric_interpolation_weights(query, neighbors) is None


def test_lookup_optional_returns_cached_interpolated(tmp_path: Path) -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    low = _interpolation_key("low", feo_fraction=0.20, temperature_K=1490.0)
    high = _interpolation_key("high", feo_fraction=0.20, temperature_K=1510.0)
    db_path = tmp_path / "interpolation.sqlite"
    _put_interpolation_row(db_path, low, liquid_fraction=0.7, sio_pa=7.0)
    _put_interpolation_row(db_path, high, liquid_fraction=0.71, sio_pa=7.05)

    store = PT0DeterminismStore("capture", db_path=db_path)
    payload = store._lookup_optional(
        "equilibrium_post_record",
        query,
        physics_bucket_key=canonical_physics_bucket_key_from_replay_key(query),
    )

    assert payload is not None
    assert rci.is_interpolated_equilibrium(payload)
    assert store.hits == 1
    assert store.last_cache_state == "cached_interpolated"
    assert store.replay_sequence[-1]["cache_state"] == "cached_interpolated"
    uncertainty = store.replay_sequence[-1]["interpolation_uncertainty"]
    assert uncertainty["dtype"] == "float64"
    assert uncertainty["vector"]["cache_distance"] > 0.0
    payload_bytes = canonical_json_bytes(payload)
    assert b"interpolation_uncertainty" in canonical_json_bytes(store.replay_sequence[-1])
    assert b"interpolation_uncertainty" not in payload_bytes
    neighbor_hashes = sorted(
        hashlib.sha256(canonical_json_bytes(key)).hexdigest()
        for key in (low, high)
    )
    requested_temperature_C = (
        query["controls"]["T_K"] - 273.15
    )
    requested_pressure_bar = query["controls"]["pressure_bar"]
    requested_fO2_log = query["controls"].get("log_fO2")
    # O2 is 10% of each neighbor's SiO pressure; equal-weight interpolation
    # preserves the binary float result instead of rounding it for the pin.
    vapor_pressures = {"O2": 0.7025000000000001, "SiO": 7.025}
    vapor_pressure_sources = {
        species: "cached_interpolated" for species in vapor_pressures
    }
    expected_payload = {
        "equilibrium_result": {
            "diagnostics": {
                "operating_point_clamped": True,
                "operating_point_transport": "reduced_real_cache_interpolation",
                "temperature_clamped": True,
                "pressure_clamped": False,
                "fO2_clamped": False,
                "requested_temperature_C": requested_temperature_C,
                "requested_pressure_bar": requested_pressure_bar,
                "requested_fO2_log": requested_fO2_log,
                "solved_temperature_C": 1000.0,
                "solved_pressure_bar": 0.01,
                "solved_fO2_log": -9.0,
                "authoritative_for_requested_conditions": False,
                "authoritative_for_solved_conditions": False,
                "backend_status": "out_of_domain",
                "backend_status_reason": "clamped_operating_point",
            },
            "phase_assemblage_available": False,
            "status": "out_of_domain",
            "temperature_C": 1000.0,
            "requested_temperature_C": requested_temperature_C,
            "pressure_bar": 0.01,
            "fO2_log": -9.0,
            "liquid_fraction": 0.705,
            "vapor_pressures_Pa": vapor_pressures,
            "phase_masses_kg": {
                "liquid": 0.705,
                "solid": 0.5 * (1.0 - 0.7) + 0.5 * (1.0 - 0.71),
            },
            "liquid_composition_wt_pct": {"SiO2": 45.0, "FeO": 10.0},
            "activity_coefficients": {"SiO2": 1.0},
            "vapor_pressures_source": vapor_pressure_sources,
            "warnings": ["cached_interpolated_linear_estimate"],
        },
        "last_vapor_pressures_source": vapor_pressure_sources,
        "last_vapor_pressure_diagnostic": {
            "source": "served_not_executed",
            "served_from": {
                "source": "cached_interpolated",
                "interpolation_mode": "linear",
                "interpolation_neighbor_key_hashes": neighbor_hashes,
            },
        },
    }
    assert payload_bytes == canonical_json_bytes(expected_payload)
    without_diagnostics = rci.interpolate_equilibrium_payload(
        query,
        [
            _candidate(low, _interpolation_payload(liquid_fraction=0.7, sio_pa=7.0)),
            _candidate(high, _interpolation_payload(liquid_fraction=0.71, sio_pa=7.05)),
        ],
        weights=[0.5, 0.5],
    )
    # The stored lookup adds the actual neighbor key hashes to its
    # served_from provenance. The direct producer call has no stored keys, so
    # compare the synthesized query result and its other projection separately.
    assert canonical_json_bytes(payload["equilibrium_result"]) == (
        canonical_json_bytes(without_diagnostics["equilibrium_result"])
    )
    assert payload["last_vapor_pressures_source"] == (
        without_diagnostics["last_vapor_pressures_source"]
    )
    served_from = payload["last_vapor_pressure_diagnostic"]["served_from"]
    assert served_from["source"] == "cached_interpolated"
    assert len(served_from["interpolation_neighbor_key_hashes"]) == 2
    assert all(
        len(key_hash) == 64
        for key_hash in served_from["interpolation_neighbor_key_hashes"]
    )
    summary = store.summary()
    assert summary["interpolation_uncertainty_points"] == 1
    assert summary["interpolation_uncertainty_ranked_table_drain"]["selected"]
    assert payload["equilibrium_result"]["liquid_fraction"] == pytest.approx(0.705)
    assert payload["equilibrium_result"]["vapor_pressures_Pa"]["SiO"] == pytest.approx(7.025)
    assert "cached_interpolated_linear_estimate" in payload["equilibrium_result"]["warnings"]
    assert "requested_fO2_log" not in payload["equilibrium_result"]
    assert "printed_fO2_echo_log" not in payload["equilibrium_result"]
    # The full expected payload below intentionally drops neighbor-owned
    # phase assemblage/species/composition rows, phase thermodynamics and
    # instances, system thermodynamic scalars, engine density/viscosity/
    # liquidus values, sulfur/ledger transitions, and engine diagnostics.
    # Those values describe another state point. The query temperature is
    # explicitly recorded as requested_temperature_C; only the named scalar
    # and map fields are interpolated.
    result = payload["equilibrium_result"]
    assert result["requested_temperature_C"] == pytest.approx(
        query["controls"]["T_K"] - 273.15
    )
    assert result["phase_assemblage_available"] is False
    assert result["status"] == "out_of_domain"
    assert not {
        "phases_present",
        "phase_species_mol",
        "phase_species_kg",
        "phase_compositions",
        "phase_thermo",
        "phase_instances",
        "system_enthalpy",
        "system_entropy",
        "system_volume",
        "solid_composition_wt_pct",
        "bulk_composition_wt_pct",
        "chem_potentials",
        "phase_affinities",
        "liquid_viscosity_Pa_s",
        "liquid_density_kg_m3",
        "liquidus_T_C",
        "sulfur_saturation",
        "ledger_transition",
    } & set(result)


def test_interpolation_strips_neighbor_engine_rows_and_uses_query_temperature() -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    low = _interpolation_key("low", feo_fraction=0.20, temperature_K=1490.0)
    high = _interpolation_key("high", feo_fraction=0.20, temperature_K=1510.0)
    neighbor_only = {
        "phases_present": ["neighbor-solid"],
        "phase_species_mol": {"neighbor-phase": {"FeO": 3.0}},
        "phase_species_kg": {"neighbor-phase": {"FeO": 2.0}},
        "phase_compositions": {"neighbor-phase": {"FeO": 90.0}},
        "liquid_viscosity_Pa_s": 7.0,
        "ledger_transition": {"neighbor": "transition"},
        "sulfur_saturation": {"neighbor": True},
        "liquidus_T_C": 1300.0,
        "liquid_density_kg_m3": 2700.0,
        "system_enthalpy": 1.0,
        "system_entropy": 2.0,
        "system_volume": 3.0,
        "system_heat_capacity_Cp": 4.0,
        "system_dVdP": 5.0,
        "system_dVdT": 6.0,
        "system_fO2_delta_QFM": 7.0,
        "system_solid_density_rhos": 8.0,
        "system_phi": 9.0,
        "system_chisqr": 10.0,
        "phase_thermo": {"neighbor-phase": {"gibbs": 11.0}},
        "solid_composition_wt_pct": {"FeO": 12.0},
        "bulk_composition_wt_pct": {"FeO": 13.0},
        "chem_potentials": {"FeO": {"neighbor": 14.0}},
        "phase_affinities": {"FeO": {"neighbor": 15.0}},
        "phase_instances": [{"name": "neighbor-phase"}],
        "neighbor_engine_extra": {"value": "not-query-evidence"},
    }
    neighbors = []
    for key, liquid_fraction, sio_pa in (
        (low, 0.7, 7.0),
        (high, 0.71, 7.05),
    ):
        payload = _interpolation_payload(
            liquid_fraction=liquid_fraction,
            sio_pa=sio_pa,
        )
        result = payload["equilibrium_result"]
        result.update(copy.deepcopy(neighbor_only))
        result.update({
            "phase_assemblage_available": True,
            "status": "neighbor-status",
            "requested_temperature_C": 999.0,
            "diagnostics": {
                "engine_status": "neighbor-only",
                "source_reaction_fO2_bar": 1.0e-6,
            },
            "temperature_C": key["controls"]["T_K"] - 273.15,
            "pressure_bar": query["controls"]["pressure_bar"],
            "fO2_log": -9.0,
        })
        neighbors.append(_candidate(key, payload))

    payload = rci.interpolate_equilibrium_payload(
        query,
        neighbors,
        weights=[0.5, 0.5],
    )
    result = payload["equilibrium_result"]

    # Interpolation byte identity changes here intentionally. These neighbor
    # engine fields are removed because they describe another state point:
    # phase assemblage/masses/composition/thermo/instances, system
    # thermodynamics, chemical potentials/affinities, liquid properties,
    # ledger transition, sulfur saturation, and unrecognized engine extras.
    # The neighbor's requested_temperature_C is also replaced with this
    # query's coordinate; none of those fields is valid query evidence.
    assert set(result).isdisjoint(neighbor_only)
    assert result["requested_temperature_C"] != 999.0
    assert set(result) == {
        "diagnostics",
        "phase_assemblage_available",
        "status",
        "temperature_C",
        "requested_temperature_C",
        "pressure_bar",
        "fO2_log",
        "liquid_fraction",
        "vapor_pressures_Pa",
        "phase_masses_kg",
        "liquid_composition_wt_pct",
        "activity_coefficients",
        "vapor_pressures_source",
        "warnings",
    }
    assert result["requested_temperature_C"] == pytest.approx(
        query["controls"]["T_K"] - 273.15
    )
    assert result["temperature_C"] == pytest.approx(
        query["controls"]["T_K"] - 273.15
    )
    assert result["phase_assemblage_available"] is False
    assert result["status"] == "ok"
    assert result["diagnostics"] == {}
    assert result["warnings"] == ["cached_interpolated_linear_estimate"]
    assert result["liquid_fraction"] == pytest.approx(0.705)
    assert result["phase_masses_kg"] == pytest.approx(
        {"liquid": 0.705, "solid": 0.295}
    )
    assert result["vapor_pressures_Pa"]["SiO"] == pytest.approx(7.025)
    assert result["liquid_composition_wt_pct"] == {
        "SiO2": 45.0,
        "FeO": 10.0,
    }


def test_obsolete_exact_row_does_not_hide_current_physics_bucket_row(
    tmp_path: Path,
) -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    bucket = _interpolation_key(
        "bucket", feo_fraction=0.20, temperature_K=1500.01,
    )
    db_path = tmp_path / "obsolete-exact-with-current-bucket.sqlite"
    old_payload = _interpolation_payload(liquid_fraction=0.4, sio_pa=5.0)
    old_payload["equilibrium_result"]["diagnostics"] = {
        "a_FeO_calphad": {
            "notices": [{
                "kind": "liquidus_unknown",
                "authority": "unknown",
                "source": "none:liquidus_gate_not_established",
            }],
        },
    }
    key_bytes = canonical_json_bytes(query)
    rrd.PT1PersistentEquilibriumStore(db_path).put(
        artifact="equilibrium_post_record",
        key=query,
        key_bytes=key_bytes,
        key_hash=hashlib.sha256(key_bytes).hexdigest(),
        payload=old_payload,
        payload_bytes=canonical_json_bytes(old_payload),
        payload_hash=hashlib.sha256(
            canonical_json_bytes(old_payload)
        ).hexdigest(),
    )
    _put_interpolation_row(
        db_path,
        bucket,
        liquid_fraction=0.7,
        sio_pa=7.0,
    )

    store = PT0DeterminismStore("capture", db_path=db_path)
    payload = store._lookup_optional(
        "equilibrium_post_record",
        query,
        physics_bucket_key=canonical_physics_bucket_key_from_replay_key(query),
    )

    assert payload is not None
    assert payload["equilibrium_result"]["liquid_fraction"] == 0.7
    assert store.replay_sequence[-1]["cache_state"] == "cached_physics_bucket"
    assert store.replay_sequence[-1]["physics_bucket_rung"] == "h40"


def test_cached_interpolation_uses_query_fo2_and_drops_neighbor_echo(
    tmp_path: Path,
) -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    query["controls"]["log_fO2"] = -9.0
    low = _interpolation_key("low", feo_fraction=0.20, temperature_K=1499.0)
    low["controls"]["log_fO2"] = -9.0001
    high = _interpolation_key("high", feo_fraction=0.20, temperature_K=1501.0)
    high["controls"]["log_fO2"] = -8.9999

    low_payload = _interpolation_payload(liquid_fraction=0.7, sio_pa=7.0)
    low_payload["equilibrium_result"].update(
        requested_fO2_log=-9.0001,
        printed_fO2_echo_log=-9.0,
        diagnostics={
            "requested_fO2_log": -9.0001,
            "printed_fO2_echo_log": -9.0,
            "source_reaction_fO2_bar": 1.0e-6,
            "activities_provider": "neighbor-engine",
        },
    )
    high_payload = _interpolation_payload(liquid_fraction=0.71, sio_pa=7.05)
    high_payload["equilibrium_result"].update(
        requested_fO2_log=-8.9999,
        printed_fO2_echo_log=-9.0,
        diagnostics={
            "requested_fO2_log": -8.9999,
            "printed_fO2_echo_log": -9.0,
            "source_reaction_fO2_bar": 1.0e-6,
            "activities_provider": "neighbor-engine",
        },
    )

    attempt = rci.attempt_cached_interpolation(
        query,
        [_candidate(low, low_payload), _candidate(high, high_payload)],
    )

    assert attempt is not None
    assert attempt["weight_info"]["weights"] == pytest.approx([0.5, 0.5])
    interpolated_result = attempt["payload"]["equilibrium_result"]
    assert interpolated_result["fO2_log"] == pytest.approx(-9.0)
    assert interpolated_result["requested_fO2_log"] == pytest.approx(-9.0)
    assert interpolated_result["printed_fO2_echo_log"] is None
    assert interpolated_result["diagnostics"]["requested_fO2_log"] == pytest.approx(-9.0)
    assert interpolated_result["diagnostics"]["printed_fO2_echo_log"] is None
    assert "source_reaction_fO2_bar" not in interpolated_result["diagnostics"]
    assert "activities_provider" not in interpolated_result["diagnostics"]
    assert attempt["payload"]["last_vapor_pressure_diagnostic"] == {
        "source": "served_not_executed",
        "served_from": {
            "source": "cached_interpolated",
            "interpolation_mode": "linear",
            "interpolation_neighbor_key_hashes": [
                str(neighbor.get("key_hash", ""))
                for neighbor in attempt["neighbors"]
            ],
        },
    }

    store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "interpolated-requested-fo2.sqlite",
    )
    store.last_cache_state = "cached_interpolated"
    sim = SimpleNamespace(
        melt=SimpleNamespace(
            fO2_log=-8.0,
            melt_fO2_log=-8.0,
        ),
    )
    replayed = store._equilibrium_from_payload(sim, attempt["payload"])

    assert replayed.fO2_log == pytest.approx(-9.0)
    assert replayed.requested_fO2_log == pytest.approx(-9.0)
    assert replayed.printed_fO2_echo_log is None
    assert replayed.diagnostics["requested_fO2_log"] == pytest.approx(-9.0)
    assert replayed.diagnostics["printed_fO2_echo_log"] is None
    assert sim.melt.fO2_log == pytest.approx(-9.0)
    assert sim.melt.melt_fO2_log == pytest.approx(-9.0)


@pytest.mark.parametrize(
    ("backend_family", "backend_name", "backend_class", "evidence_class", "backend_diagnostics"),
    [
        (
            "thermoengine",
            "ThermoEngineBackend",
            "simulator.melt_backend.thermoengine.ThermoEngineBackend",
            "melts",
            {"fO2_transport": "thermoengine_oxygen_root"},
        ),
        (
            "magemin",
            "MAGEMinBackend",
            "simulator.melt_backend.magemin.MAGEMinBackend",
            "magemin",
            {
                "applied_fO2_buffer": "mw",
                "applied_fO2_buffer_n": 0.0,
                "fO2_clamped": False,
                "authoritative_for_requested_conditions": True,
                "authoritative_for_solved_conditions": True,
            },
        ),
    ],
)
def test_cached_interpolation_preserves_legacy_engine_fo2_diagnostics(
    tmp_path: Path,
    backend_family: str,
    backend_name: str,
    backend_class: str,
    evidence_class: str,
    backend_diagnostics: dict[str, object],
) -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    query["controls"]["log_fO2"] = -9.0
    low = _interpolation_key("low", feo_fraction=0.20, temperature_K=1499.0)
    low["controls"]["log_fO2"] = -9.0001
    high = _interpolation_key("high", feo_fraction=0.20, temperature_K=1501.0)
    high["controls"]["log_fO2"] = -8.9999
    backend = {
        "backend_name": backend_name,
        "backend_class": backend_class,
        "backend_version": "test-v1",
    }
    for key in (query, low, high):
        key["backend"] = copy.deepcopy(backend)

    candidates = []
    for key, requested_fO2_log in ((low, -9.0001), (high, -8.9999)):
        payload = _interpolation_payload(liquid_fraction=0.7, sio_pa=7.0)
        payload["authority"]["backend_family"] = backend_family
        payload["authority"]["backend"] = copy.deepcopy(backend)
        payload["authority"]["evidence_class"] = evidence_class
        result = payload["equilibrium_result"]
        result["warnings"] = [f"neighbor-only:{requested_fO2_log}"]
        result["temperature_C"] = key["controls"]["T_K"] - 273.15
        result["fO2_log"] = -9.0000000005
        result["diagnostics"] = {
            **backend_diagnostics,
            "requested_fO2_log": requested_fO2_log,
            "solved_fO2_log": -9.0000000005,
        }
        candidates.append(_candidate(key, payload))

    attempt = rci.attempt_cached_interpolation(query, candidates)

    assert attempt is not None
    assert attempt["weight_info"]["mode"] == "along_trajectory_T"
    assert attempt["weight_info"]["weights"] == pytest.approx([0.5, 0.5])
    interpolated_result = attempt["payload"]["equilibrium_result"]
    assert interpolated_result["fO2_log"] == -9.0000000005
    assert "requested_fO2_log" not in interpolated_result
    assert "printed_fO2_echo_log" not in interpolated_result
    assert interpolated_result["diagnostics"] == {
        "requested_fO2_log": -9.0,
        "printed_fO2_echo_log": None,
    }
    # These backends store their requested coordinate in legacy diagnostics,
    # not the AlphaMELTS top-level fields. The producer must carry that
    # query-coordinate request forward while removing the neighbor's solve
    # diagnostics and withholding an engine-printed echo.
    assert "applied_fO2_buffer" not in interpolated_result["diagnostics"]
    assert "solved_fO2_log" not in interpolated_result["diagnostics"]
    assert interpolated_result["warnings"] == [
        "cached_interpolated_linear_estimate",
    ]

    store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / f"interpolated-{backend_family}-fo2.sqlite",
    )
    store.last_cache_state = "cached_interpolated"
    sim = SimpleNamespace(
        melt=SimpleNamespace(
            fO2_log=-8.0,
            melt_fO2_log=-8.0,
        ),
    )
    replayed = store._equilibrium_from_payload(sim, attempt["payload"])

    assert replayed.requested_fO2_log is None
    assert replayed.fO2_log == interpolated_result["fO2_log"]
    assert sim.melt.fO2_log == interpolated_result["fO2_log"]
    assert sim.melt.melt_fO2_log == interpolated_result["fO2_log"]
    assert sim.melt.fO2_log != query["controls"]["log_fO2"]


def test_interpolation_reemits_union_from_every_used_neighbor(tmp_path: Path) -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    low = _interpolation_key("low", feo_fraction=0.20, temperature_K=1490.0)
    high = _interpolation_key("high", feo_fraction=0.20, temperature_K=1510.0)
    db_path = tmp_path / "interpolation-repair-notices.sqlite"
    notices_by_hash = {
        hashlib.sha256(canonical_json_bytes(low)).hexdigest(): {
            "type": "typed_notice",
            "kind": "freeze_gate_curve_point_repaired",
            "site": "SR18",
            "temperature_C": 1490.0,
            "raw_fraction": -0.2,
            "action": "clamp_fraction",
        },
        hashlib.sha256(canonical_json_bytes(high)).hexdigest(): {
            "type": "typed_notice",
            "kind": "freeze_gate_curve_source_replaced",
            "site": "SR19",
            "failed_source": "gate_liquid_fraction",
            "replacement_source": "liquidus_solidus:backend",
        },
    }
    _put_interpolation_row(db_path, low, liquid_fraction=0.7, sio_pa=7.0)
    _put_interpolation_row(db_path, high, liquid_fraction=0.71, sio_pa=7.05)
    with sqlite3.connect(db_path) as conn:
        for key_hash, notice in notices_by_hash.items():
            conn.execute(
                f"""
                UPDATE {rrd.PT1_EQUILIBRIUM_TABLE}
                SET repair_notices_json = ?
                WHERE key_hash = ?
                """,
                (canonical_json_bytes([notice]).decode("utf-8"), key_hash),
            )

    store = PT0DeterminismStore("capture", db_path=db_path)
    candidates = store.persistent_store.list_interpolation_candidates(
        artifact="equilibrium_post_record",
        replay_scope_sha256=rci.replay_scope_for_interpolation(query),
    )
    attempt = rci.attempt_cached_interpolation(query, candidates)
    assert attempt is not None
    expected_union = [
        notices_by_hash[str(neighbor["key_hash"])]
        for neighbor in attempt["neighbors"]
    ]
    replay_sim = SimpleNamespace()
    assert store._lookup_optional(
        "equilibrium_post_record",
        query,
        physics_bucket_key=canonical_physics_bucket_key_from_replay_key(query),
        sim=replay_sim,
    ) is not None

    assert replay_sim._reduced_real_repair_notices == [
        *expected_union,
        {
            "kind": "reduced_real_cache_approximation",
            "cache_state": "cached_interpolated",
        },
    ]


def test_interpolation_candidates_refuse_corrupt_replay_scope(
    tmp_path: Path,
) -> None:
    key = _interpolation_key("stored", feo_fraction=0.20, temperature_K=1500.0)
    db_path = tmp_path / "corrupt-scope.sqlite"
    _put_interpolation_row(db_path, key, liquid_fraction=0.7, sio_pa=7.0)
    corrupt_scope = "0" * 64

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET replay_scope_sha256 = ?",
            (corrupt_scope,),
        )

    store = rrd.PT1PersistentEquilibriumStore(db_path)
    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="exact key replay scope mismatch",
    ):
        store.list_interpolation_candidates(
            artifact="equilibrium_post_record",
            replay_scope_sha256=corrupt_scope,
        )


def test_interpolation_admission_rejects_null_stored_controls(
    tmp_path: Path,
) -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    db_path = tmp_path / "null-interpolation-controls.sqlite"
    _store_raw_replay_payload(
        PT0DeterminismStore("capture", db_path=db_path),
        "equilibrium_post_record",
        query,
        _interpolation_payload(liquid_fraction=0.7, sio_pa=7.0),
    )
    original_hash = hashlib.sha256(canonical_json_bytes(query)).hexdigest()
    malformed_key = copy.deepcopy(query)
    malformed_key["controls"] = None
    malformed_key_bytes = canonical_json_bytes(malformed_key)
    malformed_hash = rrd._sha256(malformed_key_bytes)
    # Keep the original selected indexes so admission validates the damaged
    # key bytes against the row that those indexes select.
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET key_hash = ?, key_sha256 = ?, key_bytes = ? WHERE key_hash = ?",
            (
                malformed_hash,
                malformed_hash,
                sqlite3.Binary(malformed_key_bytes),
                original_hash,
            ),
        )

    replay = PT0DeterminismStore("replay", db_path=db_path)
    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="stored equilibrium replay key controls",
    ):
        replay._lookup_interpolated("equilibrium_post_record", query)


def test_interpolation_admission_keeps_large_finite_composition_non_neighbor(
    tmp_path: Path,
) -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    malformed_key = copy.deepcopy(query)
    malformed_key["composition_mol_fraction"][0][1] = 1.0e160
    db_path = tmp_path / "large-interpolation-composition.sqlite"
    # Large finite composition remains shape-valid; arithmetic excludes it.
    _put_interpolation_row(
        db_path,
        malformed_key,
        liquid_fraction=0.7,
        sio_pa=7.0,
    )

    # The retained test name predates the no-upper-bound ruling: this finite
    # value is shape-valid, and only its overflowing distance excludes it.
    assert rci.interpolation_key_domain_violation(
        malformed_key,
    ) is None
    store = rrd.PT1PersistentEquilibriumStore(db_path)
    candidates = store._list_interpolation_candidates(
        artifact="equilibrium_post_record",
        replay_scope_sha256=rci.replay_scope_for_interpolation(query),
        query_key=query,
    )
    assert len(candidates) == 1
    assert rci.greedy_nearest_neighbors(query, candidates) == []

    replay = PT0DeterminismStore("replay", db_path=db_path)
    assert replay._lookup_interpolated("equilibrium_post_record", query) is None


def test_pt1_ladder_unsnappable_stored_temperature_is_integrity_corruption(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "unsnappable-stored-temperature.sqlite"
    key = _interpolation_key("stored", feo_fraction=0.20, temperature_K=1500.0)
    _store_raw_replay_payload(
        PT0DeterminismStore("capture", db_path=db_path),
        "equilibrium_post_record",
        key,
        _interpolation_payload(liquid_fraction=0.7, sio_pa=7.0),
    )
    stored_key = copy.deepcopy(key)
    stored_key["controls"]["T_K"] = 5e-324
    stored_hash = hashlib.sha256(canonical_json_bytes(key)).hexdigest()
    stored_key_bytes = canonical_json_bytes(stored_key)
    stored_key_hash = rrd._sha256(stored_key_bytes)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET key_hash = ?, key_sha256 = ?, key_bytes = ? WHERE key_hash = ?",
            (
                stored_key_hash,
                stored_key_hash,
                sqlite3.Binary(stored_key_bytes),
                stored_hash,
            ),
        )

    rung_tag = "h40"
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    rung_hash = rrd._sha256(canonical_json_bytes(rung_key))
    assert math.isinf(
        rrd.physics_ladder_bucket_distance_from_replay_key(stored_key, rung_tag)
    )
    indexability = rrd._ladder_indexability(stored_key, rung_tag=rung_tag)
    assert isinstance(indexability, rrd.UncacheableKey)
    assert indexability.rung_tag == rung_tag
    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="stored key cannot reproduce its indexes",
    ):
        PT1PersistentEquilibriumStore(db_path)._get_by_physics_ladder_bucket(
            artifact="equilibrium_post_record",
            rung_tag=rung_tag,
            rung_key=rung_key,
            rung_hash=rung_hash,
            query_key=key,
        )


@pytest.mark.parametrize(
    ("bad_input", "prepopulate", "expected_error"),
    (
        ("physics_bucket_hash", False, rrd.UncacheableKey),
        ("physics_bucket_hash", True, rrd.UncacheableKey),
        ("payload_hash", False, rrd.UncacheablePayload),
        ("payload_collision", True, rrd.PT1PersistentStoreCorrupt),
    ),
)
def test_pt1_put_maps_fresh_candidate_integrity_rejections_to_typed_refusals(
    tmp_path: Path,
    bad_input: str,
    prepopulate: bool,
    expected_error: type[Exception],
) -> None:
    db_path = tmp_path / f"fresh-candidate-{bad_input}.sqlite"
    key = _interpolation_key("fresh", feo_fraction=0.20, temperature_K=1500.0)
    if prepopulate:
        _put_interpolation_row(db_path, key, liquid_fraction=0.7, sio_pa=7.0)
    payload = _interpolation_payload(
        liquid_fraction=0.8 if bad_input == "payload_collision" else 0.7,
        sio_pa=8.0 if bad_input == "payload_collision" else 7.0,
    )
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    kwargs: dict[str, object] = {}
    payload_hash = hashlib.sha256(payload_bytes).hexdigest()
    if bad_input == "physics_bucket_hash":
        kwargs = {
            "physics_bucket_key": bucket_key,
            "physics_bucket_bytes": bucket_bytes,
            "physics_bucket_hash": "0" * 64,
        }
    elif bad_input == "payload_hash":
        payload_hash = "0" * 64

    with pytest.raises(expected_error):
        PT1PersistentEquilibriumStore(db_path).put(
            artifact="equilibrium_post_record",
            key=key,
            key_bytes=key_bytes,
            key_hash=hashlib.sha256(key_bytes).hexdigest(),
            payload=payload,
            payload_bytes=payload_bytes,
            payload_hash=payload_hash,
            **kwargs,
        )
    with sqlite3.connect(db_path) as conn:
        row_count = conn.execute(
            f"SELECT COUNT(*) FROM {rrd.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()[0]
    assert row_count == (1 if prepopulate else 0)
    if prepopulate:
        assert PT1PersistentEquilibriumStore(db_path).get(
            artifact="equilibrium_post_record",
            key=key,
            key_bytes=key_bytes,
            key_hash=hashlib.sha256(key_bytes).hexdigest(),
        ) is not None


@pytest.mark.parametrize(
    ("bad_input", "expected_error"),
    (
        ("repair_notices_json", rrd.UncacheablePayload),
        ("payload_noncanonical", rrd.UncacheablePayload),
        ("key_bytes", rrd.UncacheableKey),
        ("physics_bucket_hash", rrd.UncacheableKey),
        ("physics_bucket_bytes", rrd.UncacheableKey),
    ),
)
def test_pt1_put_preflights_fresh_inputs_before_attached_row_lookup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_input: str,
    expected_error: type[Exception],
) -> None:
    base_db = tmp_path / f"preflight-base-{bad_input}.sqlite"
    local_db = tmp_path / f"preflight-local-{bad_input}.sqlite"
    key = _interpolation_key(
        "preflight-attached",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    payload = _interpolation_payload(liquid_fraction=0.7, sio_pa=7.0)
    _put_interpolation_row(
        base_db,
        key,
        liquid_fraction=0.7,
        sio_pa=7.0,
    )
    store = PT1PersistentEquilibriumStore(
        local_db,
        read_only_base_db_path=base_db,
    )

    key_bytes = canonical_json_bytes(key)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    payload_bytes = canonical_json_bytes(payload)
    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    kwargs: dict[str, object] = {}
    write_key_bytes = key_bytes
    if bad_input == "repair_notices_json":
        kwargs["repair_notices_json"] = "["
    elif bad_input == "payload_noncanonical":
        payload_bytes = b" " + payload_bytes
    elif bad_input == "key_bytes":
        write_key_bytes = b"{}"
    elif bad_input == "physics_bucket_bytes":
        kwargs["physics_bucket_bytes"] = b"bad"
    elif bad_input == "physics_bucket_hash":
        kwargs.update(
            physics_bucket_key=bucket_key,
            physics_bucket_bytes=bucket_bytes,
            physics_bucket_hash="0" * 64,
        )

    def fail_if_row_lookup(*args, **kwargs):
        pytest.fail("fresh-input preflight read an attached cache row")

    monkeypatch.setattr(store, "_fetch", fail_if_row_lookup)
    with pytest.raises(expected_error):
        store.put(
            artifact="equilibrium_post_record",
            key=key,
            key_bytes=write_key_bytes,
            key_hash=key_hash,
            payload=payload,
            payload_bytes=payload_bytes,
            payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
            law_disclosures=[],
            **kwargs,
        )

    with sqlite3.connect(local_db) as conn:
        (local_rows,) = conn.execute(
            f"SELECT COUNT(*) FROM {rrd.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    with sqlite3.connect(base_db) as conn:
        (base_rows,) = conn.execute(
            f"SELECT COUNT(*) FROM {rrd.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert local_rows == 0
    assert base_rows == 1


def test_pt1_write_gate_derives_key_indexes_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = _interpolation_key(
        "single-index-derivation",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    original_derive = rrd._derive_pt1_key_indexes
    derivations = 0
    gate_calls = 0
    bucket_calls = 0
    rung_bucket_calls = 0
    rung_distance_calls = 0
    indexability_calls = 0
    public_distance_calls = 0

    def record_derivation(candidate_key, *, include_ladder_distances=True):
        nonlocal derivations
        derivations += 1
        return original_derive(
            candidate_key,
            include_ladder_distances=include_ladder_distances,
        )

    original_gate = rrd._gate_row_for_write
    original_bucket = rrd.canonical_physics_bucket_key_from_replay_key
    original_rung_bucket = rrd._canonical_physics_ladder_bucket_key
    original_rung_distance = rrd._physics_ladder_bucket_distance_from_rung_key
    original_public_distance = rrd.physics_ladder_bucket_distance_from_replay_key
    original_indexability = rrd._ladder_indexability

    def record_gate(candidate_row):
        nonlocal gate_calls
        gate_calls += 1
        result = original_gate(candidate_row)
        return result

    def record_bucket(candidate_key):
        nonlocal bucket_calls
        bucket_calls += 1
        return original_bucket(candidate_key)

    def record_rung_bucket(bucket_key, rung_tag, sig_figs):
        nonlocal rung_bucket_calls
        rung_bucket_calls += 1
        return original_rung_bucket(bucket_key, rung_tag, sig_figs)

    def record_rung_distance(candidate_key, rung_tag, rung_key, **kwargs):
        nonlocal rung_distance_calls
        rung_distance_calls += 1
        return original_rung_distance(candidate_key, rung_tag, rung_key, **kwargs)

    def record_public_distance(candidate_key, rung_tag):
        nonlocal public_distance_calls
        public_distance_calls += 1
        return original_public_distance(candidate_key, rung_tag)

    def record_indexability(candidate_key, **kwargs):
        nonlocal indexability_calls
        indexability_calls += 1
        assert "validate_distances" not in kwargs
        assert "ladder_values" not in kwargs
        return original_indexability(candidate_key, **kwargs)

    monkeypatch.setattr(rrd, "_derive_pt1_key_indexes", record_derivation)
    monkeypatch.setattr(rrd, "_gate_row_for_write", record_gate)
    monkeypatch.setattr(
        rrd,
        "canonical_physics_bucket_key_from_replay_key",
        record_bucket,
    )
    monkeypatch.setattr(
        rrd,
        "_canonical_physics_ladder_bucket_key",
        record_rung_bucket,
    )
    monkeypatch.setattr(
        rrd,
        "_physics_ladder_bucket_distance_from_rung_key",
        record_rung_distance,
    )
    monkeypatch.setattr(
        rrd,
        "physics_ladder_bucket_distance_from_replay_key",
        record_public_distance,
    )
    monkeypatch.setattr(rrd, "_ladder_indexability", record_indexability)
    _put_interpolation_row(
        tmp_path / "single-index-derivation.sqlite",
        key,
        liquid_fraction=0.7,
        sio_pa=7.0,
    )

    assert gate_calls == 1
    assert derivations == 1
    assert bucket_calls == 1
    assert rung_bucket_calls == len(rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS)
    assert rung_distance_calls == len(rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS)
    assert public_distance_calls == 0
    assert indexability_calls == 2


@pytest.mark.parametrize("reader", ("bucket", "ladder", "interpolation"))
@pytest.mark.parametrize(
    "row_version",
    (None, rrd.PT1_EQUILIBRIUM_PAYLOAD_CODEC_VERSION - 1),
    ids=("missing-codec", "old-codec"),
)
@pytest.mark.parametrize(
    "corrupt_payload",
    (False, True),
    ids=("intact", "corrupt"),
)
def test_stale_codec_integrity_precedes_admission_on_physics_readers(
    tmp_path: Path,
    reader: str,
    row_version: int | None,
    corrupt_payload: bool,
) -> None:
    key = _interpolation_key("stale", feo_fraction=0.20, temperature_K=1500.0)
    db_path = tmp_path / f"stale-codec-{reader}-{row_version}.sqlite"
    _put_interpolation_row(db_path, key, liquid_fraction=0.7, sio_pa=7.0)
    key_hash = hashlib.sha256(canonical_json_bytes(key)).hexdigest()
    if corrupt_payload:
        malformed_payload = sqlite3.Binary(b"{")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
                "SET payload_bytes = ?, payload_sha256 = ?, payload_codec_version = ? "
                "WHERE key_hash = ?",
                (
                    malformed_payload,
                    hashlib.sha256(bytes(malformed_payload)).hexdigest(),
                    row_version,
                    key_hash,
                ),
            )
    else:
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
                "SET payload_codec_version = ? WHERE key_hash = ?",
                (row_version, key_hash),
            )

    store = rrd.PT1PersistentEquilibriumStore(db_path)
    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    bucket_hash = hashlib.sha256(bucket_bytes).hexdigest()
    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    rung_hash = hashlib.sha256(canonical_json_bytes(rung_key)).hexdigest()

    def read_row():
        if reader == "bucket":
            return store._get_by_physics_bucket(
                artifact="equilibrium_post_record",
                physics_bucket_key=bucket_key,
                physics_bucket_bytes=bucket_bytes,
                physics_bucket_hash=bucket_hash,
                query_key=key,
            )
        if reader == "ladder":
            return store._get_by_physics_ladder_bucket(
                artifact="equilibrium_post_record",
                rung_tag=rung_tag,
                rung_key=rung_key,
                rung_hash=rung_hash,
                query_key=key,
            )
        return store._list_interpolation_candidates(
            artifact="equilibrium_post_record",
            replay_scope_sha256=rci.replay_scope_for_interpolation(key),
            query_key=key,
        )

    if corrupt_payload:
        with pytest.raises(rrd.PT1PersistentStoreCorrupt):
            read_row()
    else:
        observed = read_row()
        assert observed == ([] if reader == "interpolation" else None)


@pytest.mark.parametrize(
    ("column", "value"),
    (
        ("git_dirty", "bad"),
        ("created_at", "not-a-timestamp"),
        ("code_version", sqlite3.Binary(b"invalid")),
        ("request_schema_version", sqlite3.Binary(b"invalid")),
        ("data_digests_json", sqlite3.Binary(b"invalid")),
        ("corpus_version", sqlite3.Binary(b"invalid")),
        ("engine_version", sqlite3.Binary(b"invalid")),
    ),
    ids=(
        "git-dirty",
        "created-at",
        "code-version",
        "request-schema-version",
        "data-digests-json",
        "corpus-version",
        "engine-version",
    ),
)
def test_pt1_attached_recapture_rejects_invalid_provenance_before_copy(
    tmp_path: Path,
    column: str,
    value: object,
) -> None:
    key = _interpolation_key(
        "provenance", feo_fraction=0.20, temperature_K=1500.0
    )
    payload = _interpolation_payload(liquid_fraction=0.7, sio_pa=7.0)
    base_db = tmp_path / f"bad-provenance-{column}-base.sqlite"
    local_db = tmp_path / f"bad-provenance-{column}-local.sqlite"
    _put_interpolation_row(base_db, key, liquid_fraction=0.7, sio_pa=7.0)
    key_hash = hashlib.sha256(canonical_json_bytes(key)).hexdigest()
    with sqlite3.connect(base_db) as conn:
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            f"SET {column} = ?, law_disclosures_json = NULL "
            "WHERE key_hash = ?",
            (value, key_hash),
        )

    recapture = rrd.PT1PersistentEquilibriumStore(
        local_db,
        read_only_base_db_path=base_db,
    )
    payload_bytes = canonical_json_bytes(payload)
    with pytest.raises(rrd.PT1PersistentStoreCorrupt):
        recapture.put(
            artifact="equilibrium_post_record",
            key=key,
            key_bytes=canonical_json_bytes(key),
            key_hash=key_hash,
            payload=payload,
            payload_bytes=payload_bytes,
            payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
            repair_notices_json=rrd.encode_repair_notices_json(
                [{"kind": "recapture_notice"}]
            ),
            law_disclosures=[],
        )

    with sqlite3.connect(local_db) as conn:
        assert conn.execute(
            f"SELECT 1 FROM {rrd.PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone() is None


def test_interpolation_refuses_attached_base_dependency_vector_mismatch(
    tmp_path: Path,
) -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    low = _interpolation_key("low", feo_fraction=0.20, temperature_K=1490.0)
    high = _interpolation_key("high", feo_fraction=0.20, temperature_K=1510.0)
    high["model"]["model"] = "other-binding"
    local_db = tmp_path / "local-binding.sqlite"
    base_db = tmp_path / "attached-other-binding.sqlite"
    _put_interpolation_row(local_db, low, liquid_fraction=0.7, sio_pa=7.0)
    _put_interpolation_row(base_db, high, liquid_fraction=0.71, sio_pa=7.05)

    with sqlite3.connect(base_db) as conn:
        stored_scope = conn.execute(
            f"SELECT replay_scope_sha256 FROM {rrd.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()[0]
    assert stored_scope == rci.replay_scope_for_interpolation(high)
    assert stored_scope != rci.replay_scope_for_interpolation(query)

    store = PT0DeterminismStore(
        "capture",
        db_path=local_db,
        read_only_base_db_path=base_db,
    )
    payload = store._lookup_optional(
        "equilibrium_post_record",
        query,
        physics_bucket_key=canonical_physics_bucket_key_from_replay_key(query),
    )

    assert payload is None
    assert store.hits == 0


@pytest.mark.parametrize(
    "shadow_with_local",
    (True, False),
    ids=("duplicate-local-wins", "explicitly-excluded"),
)
def test_interpolation_filters_shadowed_or_excluded_corrupt_candidate_before_admission(
    tmp_path: Path,
    shadow_with_local: bool,
) -> None:
    key = _interpolation_key("shared", feo_fraction=0.20, temperature_K=1490.0)
    local_db = tmp_path / "interpolation-filter-local.sqlite"
    base_db = tmp_path / "interpolation-filter-base.sqlite"
    if shadow_with_local:
        _put_interpolation_row(
            local_db,
            key,
            liquid_fraction=0.7,
            sio_pa=7.0,
        )
    _put_interpolation_row(
        base_db,
        key,
        liquid_fraction=0.8,
        sio_pa=8.0,
    )
    key_hash = hashlib.sha256(canonical_json_bytes(key)).hexdigest()
    malformed_payload = sqlite3.Binary(b"{")
    with sqlite3.connect(base_db) as conn:
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET payload_bytes = ?, payload_sha256 = ? WHERE key_hash = ?",
            (
                malformed_payload,
                hashlib.sha256(bytes(malformed_payload)).hexdigest(),
                key_hash,
            ),
        )

    store = rrd.PT1PersistentEquilibriumStore(
        local_db,
        read_only_base_db_path=base_db,
    )
    candidates = store._list_interpolation_candidates(
        artifact="equilibrium_post_record",
        replay_scope_sha256=rci.replay_scope_for_interpolation(key),
        exclude_key_hash=None if shadow_with_local else key_hash,
        query_key=key,
    )

    assert [candidate["key_hash"] for candidate in candidates] == (
        [key_hash] if shadow_with_local else []
    )


def test_interpolation_unions_known_notice_with_legacy_attached_base(
    tmp_path: Path,
) -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    low = _interpolation_key("low", feo_fraction=0.20, temperature_K=1490.0)
    high = _interpolation_key("high", feo_fraction=0.20, temperature_K=1510.0)
    target_db = tmp_path / "local.sqlite"
    base_db = tmp_path / "legacy-base.sqlite"
    notice = {"kind": "local_known_repair"}
    _put_interpolation_row(target_db, low, liquid_fraction=0.7, sio_pa=7.0)
    _put_interpolation_row(base_db, high, liquid_fraction=0.71, sio_pa=7.05)
    with sqlite3.connect(target_db) as conn:
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} SET repair_notices_json = ?",
            (canonical_json_bytes([notice]).decode("utf-8"),),
        )
    with sqlite3.connect(base_db) as conn:
        conn.execute(
            f"ALTER TABLE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN repair_notices_json"
        )
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = 'pt1-reduced-real-equilibrium-store-v2'"
        )
        conn.execute(
            f"UPDATE {rrd.PT1_METADATA_TABLE} "
            "SET value = 'pt1-reduced-real-equilibrium-store-v2' "
            "WHERE key = 'store_schema_version'"
        )

    store = PT0DeterminismStore(
        "capture",
        db_path=target_db,
        read_only_base_db_path=base_db,
    )
    replay_sim = SimpleNamespace()
    assert store._lookup_optional(
        "equilibrium_post_record",
        query,
        physics_bucket_key=canonical_physics_bucket_key_from_replay_key(query),
        sim=replay_sim,
    ) is not None

    assert replay_sim._reduced_real_repair_notices == [
        notice,
        {"kind": "repair_notices_unavailable_for_legacy_row"},
        {
            "kind": "reduced_real_cache_approximation",
            "cache_state": "cached_interpolated",
        },
    ]


def test_cached_interpolated_eval_trace_emits_feasibility_verdict(tmp_path: Path) -> None:
    from simulator.optimize.evaluate import _trace_payload_with_interpolation_feasibility
    from simulator.optimize.physics import GateMargin, ThresholdSpec

    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    low = _interpolation_key("low", feo_fraction=0.20, temperature_K=1490.0)
    high = _interpolation_key("high", feo_fraction=0.20, temperature_K=1510.0)
    db_path = tmp_path / "trace-verdict.sqlite"
    _put_interpolation_row(db_path, low, liquid_fraction=0.7, sio_pa=7.0)
    _put_interpolation_row(db_path, high, liquid_fraction=0.71, sio_pa=7.05)

    store = PT0DeterminismStore("capture", db_path=db_path)
    assert store._lookup_optional(
        "equilibrium_post_record",
        query,
        physics_bucket_key=canonical_physics_bucket_key_from_replay_key(query),
    )
    trace = _trace_payload_with_interpolation_feasibility(
        {},
        SimpleNamespace(reduced_real_cache=store.summary()),
        {
            "yield": GateMargin(
                gate="yield",
                feasible=True,
                margin=0.01,
                threshold=ThresholdSpec(
                    id="yield_min",
                    value=0.0,
                    units="fraction",
                    source="synthetic",
                    source_ref="exact synthetic trace verdict",
                ),
                observed=0.01,
                detail="synthetic exact margin",
            )
        },
    )

    assert trace["interpolation_feasibility_verdict"]["verdict"] == "indeterminate"
    assert trace["interpolation_feasibility_verdict"]["diagnostic_only"] is True


def test_lookup_optional_accepts_fully_liquid_single_phase_rows(tmp_path: Path) -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    low = _interpolation_key("low", feo_fraction=0.20, temperature_K=1490.0)
    high = _interpolation_key("high", feo_fraction=0.20, temperature_K=1510.0)
    db_path = tmp_path / "fully-liquid-interpolation.sqlite"
    _put_interpolation_row(db_path, low, liquid_fraction=1.0, sio_pa=7.0)
    _put_interpolation_row(db_path, high, liquid_fraction=1.0, sio_pa=7.05)

    store = PT0DeterminismStore("capture", db_path=db_path)
    payload = store._lookup_optional(
        "equilibrium_post_record",
        query,
        physics_bucket_key=canonical_physics_bucket_key_from_replay_key(query),
    )

    assert payload is not None
    assert store.last_cache_state == "cached_interpolated"
    assert payload["equilibrium_result"]["liquid_fraction"] == pytest.approx(1.0)
    assert "cached_interpolated_linear_estimate" in payload["equilibrium_result"]["warnings"]


def test_cached_interpolated_replay_demotes_backend_authority() -> None:
    store = PT0DeterminismStore("capture")
    store.last_cache_state = "cached_interpolated"
    sim = SimpleNamespace(
        _backend_authoritative=True,
        _last_backend_diagnostics={},
        _last_vapor_pressures_source={},
        _last_vapor_pressure_diagnostic={},
        _last_sulfur_saturation_result=None,
        _backend_status_history=[],
        melt=SimpleNamespace(fO2_log=-9.0),
    )

    result = store._equilibrium_from_payload(
        sim,
        _interpolation_payload(liquid_fraction=0.7, sio_pa=7.0),
    )

    assert sim._backend_authoritative is False
    assert sim._last_backend_diagnostics["reduced_real_cache_state"] == "cached_interpolated"
    assert result.diagnostics["reduced_real_cache_authoritative"] is False


def test_additive_exact_and_rung_paths_remain_intact(tmp_path: Path) -> None:
    query_key = _c3a_ladder_key(
        "query",
        feo_fraction=0.123446,
        temperature_K=1234.46,
    )
    h40_key = _c3a_ladder_key(
        "h40-row",
        feo_fraction=0.123444,
        temperature_K=1234.44,
    )
    db_path = tmp_path / "additive.sqlite"
    _put_c3a_payload(db_path, h40_key, "h40")

    payload, store = _lookup_c3a_payload(db_path, query_key)
    assert payload["label"] == "h40"
    assert store.replay_sequence[-1]["cache_state"] == "cached_physics_bucket"
    assert store.replay_sequence[-1]["physics_bucket_rung"] == "h40"


def test_near_phase_boundary_query_is_refused_not_interpolated(tmp_path: Path) -> None:
    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    low = _interpolation_key("low", feo_fraction=0.20, temperature_K=1400.0)
    high = _interpolation_key("high", feo_fraction=0.20, temperature_K=1600.0)
    db_path = tmp_path / "boundary.sqlite"
    _put_interpolation_row(db_path, low, liquid_fraction=0.01, sio_pa=7.0)
    _put_interpolation_row(db_path, high, liquid_fraction=0.8, sio_pa=9.0)

    store = PT0DeterminismStore("capture", db_path=db_path)
    payload = store._lookup_optional(
        "equilibrium_post_record",
        query,
        physics_bucket_key=canonical_physics_bucket_key_from_replay_key(query),
    )

    assert payload is None
    assert store.replay_sequence == []
