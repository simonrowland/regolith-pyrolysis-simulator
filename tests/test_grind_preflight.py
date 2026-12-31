from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from simulator.backends import (
    STAGE0_SUBPROCESS_FEEDSTOCK_IDS,
    real_backend_feedstock_domain_reason,
    requires_stage0_subprocess,
)
from simulator.config import load_config_bundle
from simulator.melt_backend.base import EquilibriumResult
from simulator.grind_preflight import (
    GRIND_STAGE0_NOT_APPLICABLE_FEEDSTOCK_IDS,
    GrindSourceGateError,
    STAGE0_INPROCESS_SAFE_FEEDSTOCK_IDS,
    assert_grind_feedstock_stage0_route_coverage,
    grind_feedstock_stage0_route_coverage_violations,
    assert_strict_vapor_config,
    assert_strict_vapor_result_payload,
    assert_strict_vapor_result_store,
    assert_strict_vapor_source_report,
    vapor_pressure_source_report_from_sim,
)
from simulator.optimize.results_store import _decode_result_payload
from simulator import reduced_real_determinism as rrd
from simulator import grind_preflight
from tests.test_reduced_real_pt0_determinism import (
    _put_strict_pt1_equilibrium_row,
)


def _eval_spec(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "campaign": "C2A_continuous",
        "vapor_pressure_provider_id": "builtin-vapor-pressure",
        "allow_fallback_vapor": False,
        "force_builtin_vapor_pressure": False,
    }
    payload.update(overrides)
    return payload


def _source_report(source: str = "builtin_authoritative") -> dict[str, object]:
    return {
        "species": {"Na": source, "SiO": source},
        "summary": {source: {"count": 2, "percentage": 100.0}},
        "total_species": 2,
    }


def test_stage0_route_coverage_accepts_subprocess_or_out_of_domain() -> None:
    feedstocks = {
        "covered": {"stage0_verdict_b_subprocess_required": True},
        "metallic_ood": {"composition_wt_pct": {"Fe": 100.0}},
    }

    assert_grind_feedstock_stage0_route_coverage(
        ["covered", "metallic_ood"],
        feedstocks,
        backend_name="alphamelts",
        context="test-grind",
    )


def test_stage0_route_coverage_accepts_known_safe_inprocess_feedstocks() -> None:
    feedstocks = load_config_bundle().feedstocks

    assert_grind_feedstock_stage0_route_coverage(
        sorted(STAGE0_INPROCESS_SAFE_FEEDSTOCK_IDS),
        feedstocks,
        backend_name="alphamelts",
        context="test-grind",
    )


def test_trace_citation_does_not_hide_unsupported_major_compound() -> None:
    feedstocks = {
        "synthetic": {
            "composition_wt_pct": {"SiO2": 99.0, "CaF2": 1.0},
            "trace_elements": {
                "F": {
                    "basis": "element",
                    "source": "synthetic cited fluorine row",
                }
            },
        }
    }

    assert real_backend_feedstock_domain_reason(
        "alphamelts",
        "synthetic",
        feedstocks,
    ) == "unsupported_melts_species"


def test_stage0_inprocess_safe_feedstock_ids_are_grounded() -> None:
    feedstocks = load_config_bundle().feedstocks
    safe_digest = hashlib.md5(
        json.dumps(
            sorted(STAGE0_INPROCESS_SAFE_FEEDSTOCK_IDS),
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode()
    ).hexdigest()

    assert safe_digest == "36551a152768632fa5639b5a9d53d04f"
    assert "lunar_highlands_nuw_lht_5m" in STAGE0_INPROCESS_SAFE_FEEDSTOCK_IDS
    assert {
        feedstock_id
        for feedstock_id in STAGE0_INPROCESS_SAFE_FEEDSTOCK_IDS
        if feedstock_id not in feedstocks
    } == set()
    assert {
        feedstock_id
        for feedstock_id in STAGE0_INPROCESS_SAFE_FEEDSTOCK_IDS
        if requires_stage0_subprocess(feedstock_id, feedstocks)
    } == set()
    assert {
        feedstock_id
        for feedstock_id in STAGE0_INPROCESS_SAFE_FEEDSTOCK_IDS
        if real_backend_feedstock_domain_reason("alphamelts", feedstock_id, feedstocks)
        is not None
    } == set()


def test_full_catalog_feedstocks_have_stage0_route_coverage() -> None:
    feedstocks = load_config_bundle().feedstocks
    not_applicable = set(GRIND_STAGE0_NOT_APPLICABLE_FEEDSTOCK_IDS)

    assert grind_feedstock_stage0_route_coverage_violations(
        sorted(set(feedstocks) - not_applicable),
        feedstocks,
        backend_name="alphamelts",
    ) == []
    assert not_applicable == {"lunar_highlands_lhs1_yu_2025_reference"}
    assert not_applicable <= set(feedstocks)


def test_stage0_runtime_gate_rejects_catalog_not_applicable_feedstock() -> None:
    feedstocks = load_config_bundle().feedstocks

    with pytest.raises(
        GrindSourceGateError,
        match="lunar_highlands_lhs1_yu_2025_reference.*neither subprocess-routed",
    ):
        assert_grind_feedstock_stage0_route_coverage(
            ["lunar_highlands_lhs1_yu_2025_reference"],
            feedstocks,
            backend_name="alphamelts",
            context="test-grind",
        )


def test_stage0_route_coverage_accepts_super_kreep_as_explicit_ood() -> None:
    feedstocks = load_config_bundle().feedstocks

    assert (
        real_backend_feedstock_domain_reason(
            "alphamelts",
            "targeted_super_kreep_ore",
            feedstocks,
        )
        == "unsupported_melts_species"
    )
    assert_grind_feedstock_stage0_route_coverage(
        ["targeted_super_kreep_ore"],
        feedstocks,
        backend_name="alphamelts",
        context="test-grind",
    )


def test_stage0_route_required_feedstocks_are_not_preflight_ood() -> None:
    feedstocks = load_config_bundle().feedstocks

    assert requires_stage0_subprocess("mars_perchlorate_rich", feedstocks)
    assert (
        real_backend_feedstock_domain_reason(
            "alphamelts",
            "mars_perchlorate_rich",
            feedstocks,
        )
        is None
    )
    assert {
        feedstock_id
        for feedstock_id in STAGE0_SUBPROCESS_FEEDSTOCK_IDS
        if real_backend_feedstock_domain_reason("alphamelts", feedstock_id, feedstocks)
        is not None
    } == set()


def test_stage0_preflight_ood_preserves_non_routed_rejections() -> None:
    feedstocks = load_config_bundle().feedstocks

    assert not requires_stage0_subprocess("m_type_metallic_phase", feedstocks)
    assert (
        real_backend_feedstock_domain_reason(
            "alphamelts",
            "m_type_metallic_phase",
            feedstocks,
        )
        == "non_silicate_feedstock"
    )
    assert not requires_stage0_subprocess("targeted_super_kreep_ore", feedstocks)
    assert (
        real_backend_feedstock_domain_reason(
            "alphamelts",
            "targeted_super_kreep_ore",
            feedstocks,
        )
        == "unsupported_melts_species"
    )


def test_stage0_route_coverage_rejects_uncovered_grind_feedstock() -> None:
    feedstocks = {
        "interwindow": {
            "composition_wt_pct": {
                "SiO2": 42.0,
                "Al2O3": 12.0,
                "FeO": 12.0,
                "MgO": 18.0,
                "TiO2": 0.3,
                "CaO": 10.0,
            }
        }
    }

    with pytest.raises(GrindSourceGateError, match="interwindow"):
        assert_grind_feedstock_stage0_route_coverage(
            ["interwindow"],
            feedstocks,
            backend_name="alphamelts",
            context="test-grind",
        )


def test_stage0_route_coverage_rejects_unlisted_normal_silicate() -> None:
    feedstocks = {
        "new_normal_silicate": {
            "composition_wt_pct": {
                "SiO2": 50.0,
                "Al2O3": 14.0,
                "FeO": 7.0,
                "MgO": 5.0,
                "TiO2": 0.2,
                "CaO": 10.0,
            }
        }
    }

    with pytest.raises(GrindSourceGateError, match="new_normal_silicate"):
        assert_grind_feedstock_stage0_route_coverage(
            ["new_normal_silicate"],
            feedstocks,
            backend_name="alphamelts",
            context="test-grind",
        )


def _write_result_store(
    db_path: Path,
    *,
    eval_spec: dict[str, object],
    result_blob: dict[str, object],
    notes: list[str] | None = None,
) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE results (
                cache_key TEXT PRIMARY KEY,
                eval_spec TEXT NOT NULL,
                result_blob TEXT NOT NULL,
                notes TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO results (cache_key, eval_spec, result_blob, notes)
            VALUES (?, ?, ?, ?)
            """,
            (
                "row-1",
                json.dumps(eval_spec, sort_keys=True),
                json.dumps(result_blob, sort_keys=True),
                json.dumps(notes or []),
            ),
        )


def _write_pt1_store(
    db_path: Path,
    *,
    source: str = "vaporock",
) -> None:
    # Compose cache-design PT-1 keys use selection + payload authority (not the
    # legacy key.vapor_pressure_provider blob alone). Emit both so the
    # selection/authority mismatch gate and the vaporock rejection remain
    # independently exercisable.
    provider = {
        "resolved_provider_id": source,
        "authoritative_provider_id": source,
    }
    key = {
        "schema_version": "pt1-test-key",
        "corpus_version": "test-corpus",
        "data_digests": {},
        "vapor_pressure_provider_selection": source,
        "vapor_pressure_provider": provider,
    }
    payload = {
        "equilibrium_result": {},
        "last_vapor_pressures_source": {"Na": source, "SiO": source},
        "authority": {"vapor_pressure": provider},
    }
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE reduced_real_equilibrium_payloads (
                key_hash TEXT PRIMARY KEY,
                artifact TEXT NOT NULL,
                key_bytes BLOB NOT NULL,
                payload_bytes BLOB NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO reduced_real_equilibrium_payloads
                (key_hash, artifact, key_bytes, payload_bytes)
            VALUES (?, ?, ?, ?)
            """,
            (
                "pt1-row-1",
                "equilibrium_post_record",
                json.dumps(key, sort_keys=True).encode("utf-8"),
                json.dumps(payload, sort_keys=True).encode("utf-8"),
            ),
        )


def _add_pt1_row_checksums(db_path: Path, *, store_stamp: str | None = None) -> str:
    with sqlite3.connect(db_path) as conn:
        columns = {
            str(row[1])
            for row in conn.execute(
                f"PRAGMA table_info({rrd.PT1_EQUILIBRIUM_TABLE})"
            )
        }
        for column in ("key_sha256", "payload_sha256"):
            if column not in columns:
                conn.execute(
                    f"ALTER TABLE {rrd.PT1_EQUILIBRIUM_TABLE} "
                    f"ADD COLUMN {column} TEXT"
                )
        if store_stamp is not None and "store_schema_version" not in columns:
            conn.execute(
                f"ALTER TABLE {rrd.PT1_EQUILIBRIUM_TABLE} "
                "ADD COLUMN store_schema_version TEXT"
            )
        key_bytes, payload_bytes = conn.execute(
            f"SELECT key_bytes, payload_bytes "
            f"FROM {rrd.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
        key_bytes = rrd.canonical_json_bytes(json.loads(key_bytes))
        payload_bytes = rrd.canonical_json_bytes(json.loads(payload_bytes))
        key_hash = hashlib.sha256(key_bytes).hexdigest()
        assignments = [
            "key_hash = ?",
            "key_sha256 = ?",
            "payload_sha256 = ?",
            "key_bytes = ?",
            "payload_bytes = ?",
        ]
        values: list[object] = [
            key_hash,
            key_hash,
            hashlib.sha256(payload_bytes).hexdigest(),
            sqlite3.Binary(key_bytes),
            sqlite3.Binary(payload_bytes),
        ]
        if store_stamp is not None:
            assignments.append("store_schema_version = ?")
            values.append(store_stamp)
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            f"SET {', '.join(assignments)}",
            tuple(values),
        )
    return key_hash


def test_strict_vapor_config_rejects_fallback_enabled() -> None:
    with pytest.raises(GrindSourceGateError, match="allow_fallback_vapor"):
        assert_strict_vapor_config(
            {"allow_fallback_vapor": True},
            context="profile.run",
        )

    with pytest.raises(GrindSourceGateError, match="force_builtin_vapor_pressure"):
        assert_strict_vapor_config(
            {"force_builtin_vapor_pressure": True},
            context="profile.run",
        )


def test_strict_vapor_result_store_accepts_all_builtin_authoritative_with_sio_warning(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cache.sqlite"
    _write_result_store(
        db_path,
        eval_spec=_eval_spec(),
        result_blob={
            "vapor_pressure_source_report": _source_report("builtin_authoritative"),
            "warnings": [
                "WARNING: SiO vapor pressure uses a backsolved VapoRock "
                "fallback (curve-fit), NOT first-principles"
            ],
        },
    )

    summary = assert_strict_vapor_result_store(db_path, _decode_result_payload)

    assert summary == {"rows": 1, "vapor_active_rows": 1, "source_reports": 1}


def test_strict_vapor_source_report_rejects_backsolved_vaporock_colon_label() -> None:
    source = "builtin_authoritative:backsolved_vaporock_curve_fit"
    report = {
        "species": {"K": source},
        "summary": {source: {"count": 1, "percentage": 100.0}},
        "total_species": 1,
    }

    with pytest.raises(GrindSourceGateError, match="backsolved_vaporock_curve_fit"):
        assert_strict_vapor_source_report(report, context="stored-result")


def test_strict_vapor_source_report_rejects_extrapolated_mg() -> None:
    source = (
        "builtin_authoritative:pure_component_extrapolated:"
        "extrapolated_beyond_valid_range_K"
    )
    report = {
        "species": {"Mg": source},
        "summary": {source: {"count": 1, "percentage": 100.0}},
        "total_species": 1,
    }

    with pytest.raises(GrindSourceGateError, match="pure_component_extrapolated"):
        assert_strict_vapor_source_report(report, context="stored-result")


def test_strict_vapor_source_report_rejects_pO2_floor_inversion_even_with_authoritative_head() -> None:
    """Hostile construction: head approved but floor-inversion suffix must fail."""
    source = (
        "builtin_authoritative:standard_reaction_term:"
        "melt_dissociation_pO2_floor_inverted_through_mass_action"
    )
    report = {
        "species": {"Si": source},
        "summary": {source: {"count": 1, "percentage": 100.0}},
        "total_species": 1,
    }

    with pytest.raises(
        GrindSourceGateError,
        match="melt_dissociation_pO2_floor_inverted_through_mass_action",
    ):
        assert_strict_vapor_source_report(report, context="stored-result")


def test_strict_vapor_source_report_rejects_out_of_gamma_domain_even_with_authoritative_head() -> None:
    """Hostile construction: head approved but gamma-OOR suffix must fail.

    Isolated ``out_of_gamma_domain`` (no range-extrapolation token) is the
    M08 confirm probe: the head is otherwise eligible, so a consumer that
    strips to the head would certify a gamma-domain extrapolation.
    """
    source = "builtin_authoritative:standard_reaction_term:out_of_gamma_domain"
    report = {
        "species": {"Na": source},
        "summary": {source: {"count": 1, "percentage": 100.0}},
        "total_species": 1,
    }

    with pytest.raises(GrindSourceGateError, match="out_of_gamma_domain"):
        assert_strict_vapor_source_report(report, context="stored-result")


def test_strict_vapor_source_report_accepts_in_band_na_standard_term() -> None:
    """In-band Na standard term remains certifying (M08 successful-value control)."""
    source = "builtin_authoritative:standard_reaction_term"
    report = {
        "species": {"Na": source},
        "summary": {source: {"count": 1, "percentage": 100.0}},
        "total_species": 1,
    }

    summary = assert_strict_vapor_source_report(report, context="stored-result")
    assert summary["total_species"] == 1
    assert summary["summary"]["builtin_authoritative"] >= 1
    assert summary["vapor_active"] is True


def test_strict_vapor_source_report_accepts_sibling_activity_notice() -> None:
    source = "builtin_authoritative:standard_reaction_term"
    report = {
        "species": {"Mg": source},
        "activity_sources": {
            "Mg": {
                "rung": "published_gamma",
                "source": "Sossi & Fegley 2018 Table 2",
                "x": 0.25,
                "reason": "alphaMELTS supplied no oxide-component activity",
            },
        },
        "summary": {source: {"count": 1, "percentage": 100.0}},
        "total_species": 1,
    }

    summary = assert_strict_vapor_source_report(report, context="stored-result")

    assert summary["total_species"] == 1
    assert summary["summary"]["builtin_authoritative"] == 1
    report["species"] = {"Mg": {"source": source}}
    with pytest.raises(GrindSourceGateError, match="must be 100%"):
        assert_strict_vapor_source_report(report, context="wrapped-result")


def test_vapor_pressure_source_report_from_sim_keeps_scalar_species() -> None:
    source = "builtin_authoritative:standard_reaction_term"
    activity_source = {
        "rung": "published_gamma",
        "source": "Sossi & Fegley 2018 Table 2",
        "x": 0.25,
        "reason": "alphaMELTS supplied no oxide-component activity",
    }
    sim = SimpleNamespace(
        _last_vapor_pressures_source={"Mg": source},
        _last_backend_diagnostics={
            "activity_source_by_species": {"Mg": activity_source}
        },
    )

    report = vapor_pressure_source_report_from_sim(sim)

    assert report["species"] == {"Mg": source}
    assert report["activity_sources"] == {"Mg": activity_source}


def test_strict_vapor_source_report_rejects_extrapolated_sio_even_with_authoritative_head() -> None:
    """Hostile construction: head approved but extrapolation suffix must fail.

    SiO's source-validated domain is now [1400, 2273.15] K (Bug A fix3 branch a),
    so live runtime no longer emits this suffix inside the process envelope.
    The grind gate must still reject the token if any species carries it —
    a consumer that strips to the head would fail-open.
    """
    source = (
        "builtin_authoritative:standard_reaction_term:"
        "extrapolated_beyond_valid_range_K"
    )
    report = {
        "species": {"SiO": source},
        "summary": {source: {"count": 1, "percentage": 100.0}},
        "total_species": 1,
    }

    with pytest.raises(
        GrindSourceGateError,
        match="extrapolated_beyond_valid_range_K",
    ):
        assert_strict_vapor_source_report(report, context="stored-result")


def test_strict_vapor_source_report_rejects_demoted_extrapolated_sio() -> None:
    """Demoted extrapolation head remains noncertifying for any species."""
    source = (
        "builtin_extrapolation_limited:standard_reaction_term:"
        "extrapolated_beyond_valid_range_K"
    )
    report = {
        "species": {"SiO": source},
        "summary": {source: {"count": 1, "percentage": 100.0}},
        "total_species": 1,
    }

    with pytest.raises(GrindSourceGateError, match="builtin_extrapolation_limited"):
        assert_strict_vapor_source_report(report, context="stored-result")


def test_strict_vapor_source_report_accepts_in_domain_sio_standard_term() -> None:
    """In-domain SiO standard term (incl. 2023.15 K after domain extension)."""
    source = "builtin_authoritative:standard_reaction_term"
    report = {
        "species": {"SiO": source},
        "summary": {source: {"count": 1, "percentage": 100.0}},
        "total_species": 1,
    }

    summary = assert_strict_vapor_source_report(report, context="stored-result")
    assert summary["total_species"] == 1
    assert summary["summary"]["builtin_authoritative"] >= 1


def test_strict_vapor_result_store_rejects_builtin_fallback_report(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cache.sqlite"
    _write_result_store(
        db_path,
        eval_spec=_eval_spec(),
        result_blob={
            "vapor_pressure_source_report": _source_report("builtin_fallback")
        },
    )

    with pytest.raises(GrindSourceGateError, match="builtin_fallback"):
        assert_strict_vapor_result_store(db_path, _decode_result_payload)


def test_strict_vapor_result_store_rejects_kernel_fallback_key(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cache.sqlite"
    _write_result_store(
        db_path,
        eval_spec=_eval_spec(),
        result_blob={
            "vapor_pressure_source_report": _source_report("builtin_authoritative"),
            "backend_diagnostics": {"kernel_fallback_used": "builtin-vapor-pressure"},
        },
    )

    with pytest.raises(GrindSourceGateError, match="kernel_fallback_used"):
        assert_strict_vapor_result_store(db_path, _decode_result_payload)


def test_strict_vapor_result_store_pt1_strict_off_is_explicit_noop(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cache.sqlite"
    _write_pt1_store(db_path, source="vaporock")

    summary = assert_strict_vapor_result_store(
        db_path, _decode_result_payload, strict_vapor_gate=False
    )

    assert summary == {
        "rows": 1,
        "vapor_active_rows": 0,
        "source_reports": 0,
        "pt1_noop_rows": 1,
    }


@pytest.mark.parametrize("checksum_column", ("key_sha256", "payload_sha256"))
def test_strict_vapor_pt1_strict_off_still_verifies_available_checksums(
    tmp_path: Path,
    checksum_column: str,
) -> None:
    db_path = tmp_path / f"strict-off-corrupt-{checksum_column}.sqlite"
    _write_pt1_store(db_path, source="vaporock")
    key_hash = _add_pt1_row_checksums(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            f"SET {checksum_column} = ? WHERE key_hash = ?",
            ("0" * 64, key_hash),
        )

    with pytest.raises(
        GrindSourceGateError,
        match="PT-1 stored row is corrupt",
    ):
        assert_strict_vapor_result_store(
            db_path,
            _decode_result_payload,
            strict_vapor_gate=False,
        )


def test_strict_vapor_pt1_refuses_case_variant_checksum_columns(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "strict-off-case-variant-checksums.sqlite"
    _write_pt1_store(db_path, source="vaporock")
    key_hash = _add_pt1_row_checksums(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "RENAME COLUMN key_sha256 TO KEY_SHA256"
        )
        conn.execute(
            f"ALTER TABLE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "RENAME COLUMN payload_sha256 TO PAYLOAD_SHA256"
        )
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET KEY_SHA256 = ? WHERE key_hash = ?",
            ("0" * 64, key_hash),
        )

    with pytest.raises(
        GrindSourceGateError,
        match="non-canonical column spelling",
    ):
        assert_strict_vapor_result_store(
            db_path,
            _decode_result_payload,
            strict_vapor_gate=False,
        )


def test_strict_vapor_pt1_refuses_uppercase_payload_checksum_alone(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "strict-off-uppercase-payload-checksum.sqlite"
    _write_pt1_store(db_path, source="vaporock")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN PAYLOAD_SHA256 TEXT"
        )
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET PAYLOAD_SHA256 = ?",
            ("0" * 64,),
        )

    with pytest.raises(
        GrindSourceGateError,
        match="non-canonical column spelling",
    ):
        assert_strict_vapor_result_store(
            db_path,
            _decode_result_payload,
            strict_vapor_gate=False,
        )


@pytest.mark.parametrize(
    ("column", "value"),
    (
        ("physics_bucket_sha256", "0" * 64),
        ("physics_key_bytes", b"not-json"),
    ),
    ids=("unused-bucket-hash", "unused-bucket-bytes"),
)
def test_strict_vapor_pt1_strict_off_ignores_unused_bucket_indexes(
    tmp_path: Path,
    column: str,
    value: object,
) -> None:
    db_path = tmp_path / f"strict-off-unused-index-{column}.sqlite"
    _write_pt1_store(db_path, source="builtin_authoritative")
    key_hash = _add_pt1_row_checksums(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN physics_bucket_sha256 TEXT"
        )
        conn.execute(
            f"ALTER TABLE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN physics_key_bytes BLOB"
        )
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} SET {column} = ? "
            "WHERE key_hash = ?",
            (value, key_hash),
        )

    summary = assert_strict_vapor_result_store(
        db_path,
        _decode_result_payload,
        strict_vapor_gate=False,
    )

    assert summary == {
        "rows": 1,
        "vapor_active_rows": 0,
        "source_reports": 0,
        "pt1_noop_rows": 1,
    }


def test_strict_vapor_pt1_compact_layout_accepts_legacy_stamp_with_checksums(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "strict-pt1-compact-legacy-stamp.sqlite"
    _write_pt1_store(db_path, source="builtin_authoritative")
    _add_pt1_row_checksums(db_path, store_stamp="pt1")

    summary = assert_strict_vapor_result_store(
        db_path,
        _decode_result_payload,
        strict_vapor_gate=True,
    )

    assert summary["rows"] == 1


def test_strict_vapor_pt1_compact_layout_strict_off_accepts_checksums(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "strict-off-pt1-compact-checksummed.sqlite"
    _write_pt1_store(db_path, source="builtin_authoritative")
    _add_pt1_row_checksums(db_path, store_stamp="pt1")

    summary = assert_strict_vapor_result_store(
        db_path,
        _decode_result_payload,
        strict_vapor_gate=False,
    )

    assert summary == {
        "rows": 1,
        "vapor_active_rows": 0,
        "source_reports": 0,
        "pt1_noop_rows": 1,
    }


def test_strict_vapor_pt1_v3_layout_strict_off_accepts_checksums(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "strict-off-pt1-v3-checksummed.sqlite"
    _put_strict_pt1_equilibrium_row(db_path, source="builtin_authoritative")

    summary = assert_strict_vapor_result_store(
        db_path,
        _decode_result_payload,
        strict_vapor_gate=False,
    )

    assert summary == {
        "rows": 1,
        "vapor_active_rows": 0,
        "source_reports": 0,
        "pt1_noop_rows": 1,
    }


def test_strict_vapor_pt1_preflight_ignores_extra_nullable_bucket_stamp(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "strict-off-compact-extra-bucket-stamp.sqlite"
    _write_pt1_store(db_path, source="builtin_authoritative")
    _add_pt1_row_checksums(db_path, store_stamp="pt1")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN physics_bucket_schema_version TEXT"
        )

    summary = assert_strict_vapor_result_store(
        db_path,
        _decode_result_payload,
        strict_vapor_gate=False,
    )

    assert summary["pt1_noop_rows"] == 1


def test_strict_vapor_result_store_rejects_unrecognized_schema(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cache.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE unrelated (id TEXT PRIMARY KEY)")

    with pytest.raises(GrindSourceGateError, match="unrecognized cache schema"):
        assert_strict_vapor_result_store(db_path, _decode_result_payload)


def test_strict_vapor_result_store_pt1_strict_on_rejects_vaporock(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cache.sqlite"
    _write_pt1_store(db_path, source="vaporock")

    with pytest.raises(GrindSourceGateError, match="vaporock"):
        assert_strict_vapor_result_store(
            db_path, _decode_result_payload, strict_vapor_gate=True
        )


@pytest.mark.parametrize(
    "corrupt_row",
    ("deep-key", "invalid-utf8", "overflow-total"),
)
def test_strict_vapor_pt1_preflight_uses_stored_row_admission(
    tmp_path: Path,
    corrupt_row: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "strict-pt1-deep-key.sqlite"
    _write_pt1_store(db_path, source="builtin-vapor-pressure")
    decoded_contexts: list[str] = []
    policy_walk_started: list[bool] = []
    with sqlite3.connect(db_path) as conn:
        if corrupt_row == "deep-key":
            (stored_key_bytes,) = conn.execute(
                f"SELECT key_bytes FROM {rrd.PT1_EQUILIBRIUM_TABLE}"
            ).fetchone()
            key_bytes = (
                bytes(stored_key_bytes)[:-1]
                + b',"nested":'
                + b"[" * 900
                + b"0"
                + b"]" * 900
                + b"}"
            )
            assert isinstance(json.loads(key_bytes), dict)
            conn.execute(
                f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} SET key_bytes = ?",
                (sqlite3.Binary(key_bytes),),
            )
            original_kernel_fallback_path = grind_preflight._kernel_fallback_path
            original_json_mapping = grind_preflight._json_mapping

            def record_json_mapping(raw, context):
                value = original_json_mapping(raw, context)
                decoded_contexts.append(context.rsplit(".", 1)[-1])
                return value

            def recurse_under_test_limit(payload, path="$"):
                # Keep JSON decoding at the normal limit; fail only in this walk.
                original_limit = sys.getrecursionlimit()
                try:
                    if not policy_walk_started:
                        sys.setrecursionlimit(256)
                        policy_walk_started.append(True)
                    return original_kernel_fallback_path(payload, path)
                finally:
                    if original_limit > sys.getrecursionlimit():
                        sys.setrecursionlimit(original_limit)

            monkeypatch.setattr(
                grind_preflight,
                "_json_mapping",
                record_json_mapping,
            )
            monkeypatch.setattr(
                grind_preflight,
                "_kernel_fallback_path",
                recurse_under_test_limit,
            )
        elif corrupt_row == "invalid-utf8":
            conn.execute(
                f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} SET key_bytes = ?",
                (sqlite3.Binary(b'{"source":"\xff"}'),),
            )
        else:
            (stored_payload_bytes,) = conn.execute(
                f"SELECT payload_bytes FROM {rrd.PT1_EQUILIBRIUM_TABLE}"
            ).fetchone()
            payload = json.loads(stored_payload_bytes)
            payload_prefix = json.dumps(payload, separators=(",", ":")).encode()
            payload_bytes = payload_prefix[:-1] + (
                b',"vapor_pressure_source_report":{"species":'
                b'{"Na":"builtin-vapor-pressure",'
                b'"SiO":"builtin-vapor-pressure"},"total_species":1e400}}'
            )
            assert json.loads(payload_bytes)["vapor_pressure_source_report"][
                "total_species"
            ] == float("inf")
            conn.execute(
                f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} SET payload_bytes = ?",
                (sqlite3.Binary(payload_bytes),),
            )

    with pytest.raises(GrindSourceGateError):
        assert_strict_vapor_result_store(
            db_path,
            _decode_result_payload,
            strict_vapor_gate=True,
        )
    if corrupt_row == "deep-key":
        assert decoded_contexts == ["key", "payload"]
        assert policy_walk_started == [True]


def test_strict_vapor_pt1_preflight_uses_table_layout_when_row_stamp_is_damaged(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "strict-pt1-current-layout-damaged-stamp.sqlite"
    key = {
        "schema_version": "pt1-test-key",
        "namespace_id": "alphamelts:strict-stamp-test",
        "composition_mol_fraction": [["FeO", 0.5], ["SiO2", 0.5]],
        "vapor_pressure_provider_selection": "builtin-vapor-pressure",
        "controls": {"T_K": 1500.0, "pO2_bar": 1.0e-6},
    }
    key_bytes = rrd.canonical_json_bytes(key)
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
            "provider": rrd._provider_authority_payload(
                resolved_provider_id="alphamelts-diagnostic",
                resolved_role="authoritative",
                authoritative_provider_id="alphamelts-diagnostic",
                fallback_provider_id=None,
                fallback_allowed=False,
                model="MELTSv1.0.2",
                mode="subprocess",
            ),
            "vapor_pressure": rrd._provider_authority_payload(
                resolved_provider_id="builtin-vapor-pressure",
                resolved_role="authoritative",
                authoritative_provider_id="builtin-vapor-pressure",
                fallback_provider_id=None,
                fallback_allowed=False,
                model="BuiltinVaporPressureProvider",
                mode="BuiltinVaporPressureProvider",
            ),
        },
        "equilibrium_result": {},
    }
    payload_bytes = rrd.canonical_json_bytes(payload)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    rrd.PT1PersistentEquilibriumStore(db_path).put(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
    )
    with sqlite3.connect(db_path) as conn:
        (original_payload_sha256,) = conn.execute(
            f"SELECT payload_sha256 FROM {rrd.PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = ? WHERE key_hash = ?",
            ("pt1", key_hash),
        )
        (stored_payload_sha256,) = conn.execute(
            f"SELECT payload_sha256 FROM {rrd.PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert stored_payload_sha256 == original_payload_sha256

    with pytest.raises(
        GrindSourceGateError,
        match="missing last_vapor_pressures_source provenance",
    ):
        assert_strict_vapor_result_store(
            db_path,
            _decode_result_payload,
            strict_vapor_gate=True,
        )


def test_checksum_aware_pt1_preflight_ignores_unrelated_created_at(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "strict-pt1-unrelated-created-at.sqlite"
    _write_pt1_store(db_path, source="builtin_authoritative")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN created_at TEXT"
        )
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} SET created_at = ?",
            ("",),
        )

    summary = assert_strict_vapor_result_store(
        db_path,
        _decode_result_payload,
        strict_vapor_gate=False,
    )

    assert summary["rows"] == 1


def test_strict_vapor_pt1_preflight_passes_caller_approved_sources(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "strict-pt1-custom-approved-source.sqlite"
    approved_source = "custom-certified-vapor"
    _write_pt1_store(db_path, source=approved_source)
    with sqlite3.connect(db_path) as conn:
        (key_hash,) = conn.execute(
            f"SELECT key_hash FROM {rrd.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
        (payload_bytes,) = conn.execute(
            f"SELECT payload_bytes FROM {rrd.PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        payload = json.loads(payload_bytes)
        result = EquilibriumResult(
            status="ok",
            temperature_C=1200.0,
            pressure_bar=0.001,
            liquid_fraction=1.0,
            phases_present=["liquid"],
            phase_masses_kg={"liquid": 1.0},
            liquid_composition_wt_pct={"SiO2": 45.0},
            vapor_pressures_Pa={"Na": 1.0, "SiO": 1.0},
            vapor_pressures_source={"Na": approved_source, "SiO": approved_source},
            fO2_log=-8.0,
            warnings=[],
        )
        result_payload = {
            field.name: rrd._json_ready(getattr(result, field.name))
            for field in rrd._equilibrium_result_payload_fields()
            if not (
                field.name in rrd._EQUILIBRIUM_RESULT_FIELDS_OMITTED_WHEN_NONE
                and getattr(result, field.name) is None
            )
        }
        payload["equilibrium_result"] = result_payload
        payload["last_vapor_pressures_source"] = dict(
            result_payload["vapor_pressures_source"]
        )
        payload["last_vapor_pressure_diagnostic"] = {}
        replayable_payload_bytes = rrd.canonical_json_bytes(payload)
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET payload_bytes = ? WHERE key_hash = ?",
            (
                sqlite3.Binary(replayable_payload_bytes),
                key_hash,
            ),
        )

    summary = assert_strict_vapor_result_store(
        db_path,
        _decode_result_payload,
        approved_sources=frozenset({approved_source}),
        strict_vapor_gate=True,
    )

    assert summary == {"rows": 1, "vapor_active_rows": 1, "source_reports": 1}


def test_strict_vapor_preflight_rejects_admission_payload_rejection(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "strict-pt1-null-gate-payload.sqlite"
    _write_pt1_store(db_path, source="builtin-vapor-pressure")
    null_payload_bytes = rrd.canonical_json_bytes(None)
    with sqlite3.connect(db_path) as conn:
        (key_hash,) = conn.execute(
            f"SELECT key_hash FROM {rrd.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
        conn.execute(
            f"UPDATE {rrd.PT1_EQUILIBRIUM_TABLE} "
            "SET artifact = ?, payload_bytes = ? WHERE key_hash = ?",
            (
                "freeze_gate_curve",
                sqlite3.Binary(null_payload_bytes),
                key_hash,
            ),
        )

    with pytest.raises(
        GrindSourceGateError,
        match="expected JSON mapping",
    ):
        assert_strict_vapor_result_store(
            db_path,
            _decode_result_payload,
            strict_vapor_gate=True,
        )


def test_strict_vapor_result_payload_rejects_nested_vaporock_provider_id() -> None:
    payload = {
        "result_blob": {
            "vapor_pressure_source_report": _source_report("builtin_authoritative"),
            "backend_diagnostics": {
                "vapor_pressure_provider_id": "vaporock"
            },
        }
    }

    with pytest.raises(GrindSourceGateError, match="vaporock"):
        assert_strict_vapor_result_payload(
            payload,
            context="stored-result",
            require_source_report=True,
        )


def test_strict_vapor_result_store_requires_report_for_vapor_active_result(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cache.sqlite"
    _write_result_store(
        db_path,
        eval_spec=_eval_spec(campaign="C4"),
        result_blob={"warnings": []},
    )

    with pytest.raises(GrindSourceGateError, match="missing vapor_pressure_source_report"):
        assert_strict_vapor_result_store(db_path, _decode_result_payload)


@pytest.mark.parametrize(
    ("artifact", "selection", "payload", "accepted"),
    [
        ("freeze_gate_curve", "builtin-vapor-pressure", {"curve": {}}, True),
        ("freeze_gate_curve", "vaporock", {"curve": {}}, False),
        ("freeze_gate_curve", "", {"curve": {}}, False),
        # The key names no provider at all: nothing to check, as before.
        ("freeze_gate_curve", None, {"curve": {}}, True),
        # An identity in the row still has to pass and to match the key.
        (
            "freeze_gate_curve",
            "builtin-vapor-pressure",
            {"curve": {}, "authority": {"vapor_pressure": {
                "resolved_provider_id": "vaporock",
            }}},
            False,
        ),
        # Vapour results never take their source from the key.
        (
            "freeze_gate_curve",
            "builtin-vapor-pressure",
            {"curve": {}, "last_vapor_pressures_source": {
                "Na": "builtin_authoritative",
            }},
            False,
        ),
        (
            "freeze_gate_curve",
            "builtin-vapor-pressure",
            {"curve": {}, "equilibrium_result": {}},
            False,
        ),
        (
            "freeze_gate_curve",
            "builtin-vapor-pressure",
            {"curve": {}, "last_vapor_pressure_diagnostic": {
                "vapor_pressures_Pa": {"Na": 1.0},
            }},
            False,
        ),
        ("equilibrium_post_record", "builtin-vapor-pressure", {"curve": {}}, False),
    ],
)
def test_strict_gate_curve_row_takes_its_vapor_source_from_the_key(
    artifact, selection, payload, accepted
) -> None:
    def check():
        return grind_preflight.assert_strict_vapor_pt1_row(
            artifact=artifact,
            key={"vapor_pressure_provider_selection": selection},
            payload=payload,
        )

    if accepted:
        check()
    else:
        with pytest.raises(GrindSourceGateError):
            check()
