"""Fail-loud gates for strict live vapor-pressure grind runs."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from simulator.vapor_pressure_report import vapor_pressure_source_report_fields


APPROVED_LIVE_VAPOR_SOURCES = frozenset({"builtin_authoritative"})
VAPOR_ACTIVE_CAMPAIGN_PREFIXES = ("C2A", "C2B", "C4")
_PT1_EQUILIBRIUM_TABLE = "reduced_real_equilibrium_payloads"
_PSEUDO_VAPOROCK_CURVE_FIT_SOURCE = "vaporock_backsolved_curve_fit"
_PSEUDO_VAPOROCK_CURVE_FIT_SUFFIX = "backsolved_vaporock_curve_fit"
STAGE0_INPROCESS_SAFE_FEEDSTOCK_IDS = frozenset(
    {
        "lunar_highland",
        "lunar_highlands_lhs1",
        "lunar_highlands_nuw_lht_5m",
        "lunar_pkt_kreep_average",
        "lunar_spa_kreep_influenced",
        "mars_global_mgs1",
    }
)
GRIND_STAGE0_NOT_APPLICABLE_FEEDSTOCK_IDS = frozenset(
    {
        # Yu et al. 2025 Table 1 is retained only to reproduce that experiment;
        # the canonical lunar_highlands_lhs1 entry is the process feedstock.
        "lunar_highlands_lhs1_yu_2025_reference",
    }
)
# Grounding: 2026-06-30/2026-07-01 C6 grind manifest/catalog sweep. These IDs
# are present in the catalog/manifests, are not spinel-routed, are not
# real-backend OOD, and are the known fast in-process class that fix2
# accidentally failed loud on. lunar_highlands_nuw_lht_5m is provenance-blocked
# for quantitative runs, so its 2026-07-01 smoke used an unblocked clone with
# the same oxide vector; stage-0 reached c0b_path_ab_pause in 30 h under a 300 s
# process timeout.
# targeted_super_kreep_ore is manifest-covered but explicit OOD
# (unsupported_melts_species), not safe in-process.


class GrindSourceGateError(RuntimeError):
    """Strict grind source-policy violation."""


def assert_grind_feedstock_stage0_route_coverage(
    feedstock_ids: Sequence[str],
    feedstocks: Mapping[str, Any] | None,
    *,
    backend_name: str,
    context: str,
) -> None:
    violations = grind_feedstock_stage0_route_coverage_violations(
        feedstock_ids,
        feedstocks,
        backend_name=backend_name,
    )
    if violations:
        raise GrindSourceGateError(
            f"{context}: grind_stage0_route_coverage requires every grind "
            "feedstock to be subprocess-routed, explicitly out_of_domain, "
            "or confirmed safe in-process; "
            + "; ".join(violations)
        )


def grind_feedstock_stage0_route_coverage_violations(
    feedstock_ids: Sequence[str],
    feedstocks: Mapping[str, Any] | None,
    *,
    backend_name: str,
) -> list[str]:
    from simulator.backends import (
        real_backend_feedstock_domain_reason,
        requires_stage0_subprocess,
    )

    violations: list[str] = []
    seen: set[str] = set()
    for raw_id in feedstock_ids:
        feedstock_id = str(raw_id or "").strip()
        if not feedstock_id or feedstock_id in seen:
            continue
        seen.add(feedstock_id)
        if requires_stage0_subprocess(feedstock_id, feedstocks):
            continue
        out_of_domain_reason = real_backend_feedstock_domain_reason(
            backend_name,
            feedstock_id,
            feedstocks,
        )
        if out_of_domain_reason is not None:
            continue
        if is_stage0_inprocess_safe_feedstock(feedstock_id, feedstocks):
            continue
        if not isinstance(feedstocks, Mapping) or feedstock_id not in feedstocks:
            violations.append(f"{feedstock_id}: missing feedstock catalog entry")
        else:
            violations.append(
                f"{feedstock_id}: neither subprocess-routed nor out_of_domain "
                "nor confirmed safe in-process"
            )
    return violations


def is_stage0_inprocess_safe_feedstock(
    feedstock_id: str | None,
    feedstocks: Mapping[str, Any] | None,
) -> bool:
    normalized_id = str(feedstock_id or "").strip()
    return (
        normalized_id in STAGE0_INPROCESS_SAFE_FEEDSTOCK_IDS
        and isinstance(feedstocks, Mapping)
        and normalized_id in feedstocks
    )


def assert_strict_vapor_config(
    config: Mapping[str, Any] | None,
    *,
    context: str,
    approved_sources: frozenset[str] = APPROVED_LIVE_VAPOR_SOURCES,
    forbid_fallback_provider_id: bool = False,
) -> None:
    violations = strict_vapor_config_violations(
        config,
        context=context,
        approved_sources=approved_sources,
        forbid_fallback_provider_id=forbid_fallback_provider_id,
    )
    if violations:
        raise GrindSourceGateError("; ".join(violations))


def strict_vapor_config_violations(
    config: Mapping[str, Any] | None,
    *,
    context: str,
    approved_sources: frozenset[str] = APPROVED_LIVE_VAPOR_SOURCES,
    forbid_fallback_provider_id: bool = False,
) -> list[str]:
    if not isinstance(config, Mapping):
        return []

    violations: list[str] = []
    for item_context, item in _config_blocks(config, context):
        force_builtin = item.get("force_builtin_vapor_pressure", False)
        if _truthy(force_builtin):
            violations.append(
                f"{item_context}: force_builtin_vapor_pressure must be False"
            )

        allow_fallback = item.get("allow_fallback_vapor", False)
        if _truthy(allow_fallback):
            violations.append(f"{item_context}: allow_fallback_vapor must be False")

        provider_id = str(item.get("vapor_pressure_provider_id", "") or "").strip()
        if provider_id and _source_authority(provider_id) not in approved_sources:
            violations.append(
                f"{item_context}: vapor_pressure_provider_id must be one of "
                f"{sorted(approved_sources)}, got {provider_id!r}"
            )

        fallback_provider = str(
            item.get("vapor_pressure_fallback_provider_id", "") or ""
        ).strip()
        if forbid_fallback_provider_id and fallback_provider:
            violations.append(
                f"{item_context}: vapor_pressure_fallback_provider_id must be absent "
                "in strict persisted rows"
            )
    return violations


def assert_strict_vapor_source_report(
    report: Mapping[str, Any] | None,
    *,
    context: str,
    approved_sources: frozenset[str] = APPROVED_LIVE_VAPOR_SOURCES,
    require_nonempty: bool = True,
) -> dict[str, Any]:
    if not isinstance(report, Mapping):
        if require_nonempty:
            raise GrindSourceGateError(
                f"{context}: vapor_pressure_source_report must be a non-empty mapping"
            )
        return {"vapor_active": False, "total_species": 0, "summary": {}}

    species = report.get("species")
    if not isinstance(species, Mapping):
        species = {}

    try:
        total_species = int(report.get("total_species", len(species)) or 0)
    except (TypeError, ValueError):
        raise GrindSourceGateError(
            f"{context}: vapor_pressure_source_report.total_species must be an int"
        ) from None

    if total_species <= 0 or not species:
        if require_nonempty:
            raise GrindSourceGateError(
                f"{context}: vapor-active result has empty "
                "vapor_pressure_source_report"
            )
        return {"vapor_active": False, "total_species": total_species, "summary": {}}

    counts = Counter(_source_authority(source) for source in species.values())
    bad_sources = {
        str(source)
        for species_name, source in species.items()
        if _source_authority(source) not in approved_sources
        or _is_noncertifying_vapor_extrapolation(species_name, source)
    }
    summary = report.get("summary")
    if isinstance(summary, Mapping):
        for source, item in summary.items():
            if _source_authority(source) in approved_sources:
                continue
            count = _summary_count(item)
            if count > 0:
                bad_sources.add(str(source))

    if bad_sources:
        raise GrindSourceGateError(
            f"{context}: vapor_pressure_source_report must be 100% "
            f"{sorted(approved_sources)}; rejected sources={sorted(bad_sources)}"
        )

    approved_count = sum(count for source, count in counts.items() if source in approved_sources)
    if approved_count != total_species:
        raise GrindSourceGateError(
            f"{context}: vapor_pressure_source_report total mismatch: "
            f"{approved_count}/{total_species} approved live sources"
        )

    return {
        "vapor_active": True,
        "total_species": total_species,
        "summary": dict(sorted(counts.items())),
    }


def assert_strict_vapor_provider_identity(
    identity: Mapping[str, Any] | None,
    *,
    context: str,
    approved_sources: frozenset[str] = APPROVED_LIVE_VAPOR_SOURCES,
) -> None:
    if not isinstance(identity, Mapping) or not identity:
        raise GrindSourceGateError(
            f"{context}: vapor_pressure_provider must identify a live source"
        )

    resolved = str(identity.get("resolved_provider_id", "") or "").strip()
    if not resolved or _source_authority(resolved) not in approved_sources:
        raise GrindSourceGateError(
            f"{context}: vapor_pressure_provider.resolved_provider_id must be "
            f"one of {sorted(approved_sources)}, got {resolved!r}"
        )

    authoritative = str(
        identity.get("authoritative_provider_id", "") or ""
    ).strip()
    if authoritative and _source_authority(authoritative) not in approved_sources:
        raise GrindSourceGateError(
            f"{context}: vapor_pressure_provider.authoritative_provider_id "
            f"must be one of {sorted(approved_sources)}, got {authoritative!r}"
        )

    fallback = str(identity.get("fallback_provider_id", "") or "").strip()
    if fallback:
        raise GrindSourceGateError(
            f"{context}: vapor_pressure_provider.fallback_provider_id must be absent "
            "in strict persisted rows"
        )

    if _truthy(identity.get("fallback_allowed", False)):
        raise GrindSourceGateError(
            f"{context}: vapor_pressure_provider.fallback_allowed must be False"
        )


def assert_strict_vapor_pt1_row(
    *,
    artifact: str,
    key: Mapping[str, Any],
    payload: Mapping[str, Any],
    key_hash: str | None = None,
    context: str | None = None,
    approved_sources: frozenset[str] = APPROVED_LIVE_VAPOR_SOURCES,
) -> dict[str, Any]:
    """Canonical strict-vapor gate for one PT-1 equilibrium table row."""

    artifact_name = str(artifact)
    row_context = context or f"PT-1 strict corpus {artifact_name}:{key_hash or '<unknown>'}"
    if not isinstance(payload, Mapping):
        raise GrindSourceGateError(
            f"{row_context}: payload must be a mapping"
        )
    vapor_active = _pt1_row_requires_vapor_source_provenance(artifact_name, payload)

    vapor_selection = key.get("vapor_pressure_provider_selection")
    authority = payload.get("authority") if isinstance(payload, Mapping) else None
    vapor_provider = (
        authority.get("vapor_pressure")
        if isinstance(authority, Mapping)
        else None
    )
    if (
        artifact_name == "freeze_gate_curve"
        and vapor_provider is None
        and vapor_selection is not None
        and not vapor_active
        and not payload.get("last_vapor_pressures_source")
    ):
        # A liquid-fraction curve does not depend on vapour pressure, and its
        # row stores none. The replay key names the resolved provider, so that
        # is the identity to check. A row with vapour results needs its own.
        vapor_provider = {"resolved_provider_id": vapor_selection}
    if artifact_name == "equilibrium_post_record" or vapor_selection is not None:
        assert_strict_vapor_provider_identity(
            vapor_provider if isinstance(vapor_provider, Mapping) else None,
            context=f"{row_context}:key",
            approved_sources=approved_sources,
        )
        resolved_selection = str(
            vapor_provider.get("resolved_provider_id", "")
            if isinstance(vapor_provider, Mapping)
            else ""
        ).strip()
        if str(vapor_selection or "").strip() != resolved_selection:
            raise GrindSourceGateError(
                f"{row_context}: vapor provider selection/authority mismatch: "
                f"key={vapor_selection!r}, authority={resolved_selection!r}"
            )

    gate_payload: dict[str, Any] = {
        "key": key,
        "payload": payload,
    }
    source_report = _vapor_pressure_source_report_from_pt1_payload(payload)
    if source_report is None:
        if vapor_active:
            raise GrindSourceGateError(
                f"{row_context}: missing last_vapor_pressures_source provenance"
            )
    else:
        gate_payload["vapor_pressure_source_report"] = source_report

    return assert_strict_vapor_result_payload(
        gate_payload,
        context=row_context,
        require_source_report=vapor_active,
        approved_sources=approved_sources,
    )


def _pt1_row_requires_vapor_source_provenance(
    artifact: str,
    payload: Mapping[str, Any],
) -> bool:
    return str(artifact) == "equilibrium_post_record" or "equilibrium_result" in payload


def _vapor_pressure_source_report_from_pt1_payload(
    payload: Mapping[str, Any],
) -> dict[str, object] | None:
    sources = payload.get("last_vapor_pressures_source")
    if not isinstance(sources, Mapping) or not sources:
        return None
    source_by_species = {
        str(species): str(source)
        for species, source in sorted(sources.items())
        if source is not None
    }
    if not source_by_species:
        return None
    return vapor_pressure_source_report_fields(
        source_by_species,
        payload.get("activity_source_by_species"),
    )


def vapor_pressure_source_report_from_sim(sim: Any) -> dict[str, object]:
    diagnostics = dict(getattr(sim, "_last_backend_diagnostics", {}) or {})
    return vapor_pressure_source_report_fields(
        getattr(sim, "_last_vapor_pressures_source", {}) or {},
        diagnostics.get("activity_source_by_species"),
    )


def assert_strict_vapor_result_payload(
    payload: Mapping[str, Any],
    *,
    context: str,
    require_source_report: bool,
    approved_sources: frozenset[str] = APPROVED_LIVE_VAPOR_SOURCES,
) -> dict[str, Any]:
    fallback_path = _kernel_fallback_path(payload)
    if fallback_path is not None:
        raise GrindSourceGateError(
            f"{context}: kernel_fallback_used present at {fallback_path}"
        )

    fallback_provider = _fallback_provider_id_path(payload)
    if fallback_provider is not None:
        path, value = fallback_provider
        raise GrindSourceGateError(
            f"{context}: fallback provider id {value!r} present at {path}"
        )

    provider_violation = _provider_id_policy_violation_path(
        payload, approved_sources
    )
    if provider_violation is not None:
        path, value = provider_violation
        raise GrindSourceGateError(
            f"{context}: vapor_pressure_provider_id must be one of "
            f"{sorted(approved_sources)}, got {value!r} at {path}"
        )

    reports = list(_source_reports(payload))
    if not reports:
        if require_source_report:
            raise GrindSourceGateError(
                f"{context}: vapor-active result missing "
                "vapor_pressure_source_report"
            )
        return {"source_reports": 0, "vapor_active": False, "total_species": 0}

    total_species = 0
    vapor_active = False
    for index, report in enumerate(reports, start=1):
        summary = assert_strict_vapor_source_report(
            report,
            context=f"{context}:vapor_pressure_source_report[{index}]",
            approved_sources=approved_sources,
            require_nonempty=require_source_report,
        )
        total_species += int(summary["total_species"])
        vapor_active = vapor_active or bool(summary["vapor_active"])
    return {
        "source_reports": len(reports),
        "vapor_active": vapor_active,
        "total_species": total_species,
    }


def assert_strict_vapor_result_store(
    db_path: Path,
    decode_result_payload: Callable[[Any, Any], tuple[Any, Any]],
    *,
    context: str | None = None,
    approved_sources: frozenset[str] = APPROVED_LIVE_VAPOR_SOURCES,
    strict_vapor_gate: bool = False,
) -> dict[str, int]:
    if not db_path.exists():
        return {"rows": 0, "vapor_active_rows": 0, "source_reports": 0}

    context = context or str(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        table = _sqlite_table_exists(conn, "results")
        if not table:
            if _sqlite_table_exists(conn, _PT1_EQUILIBRIUM_TABLE):
                return _strict_vapor_pt1_store_summary(
                    conn,
                    context=context,
                    approved_sources=approved_sources,
                    strict_vapor_gate=strict_vapor_gate,
                )
            raise GrindSourceGateError(
                f"{context}: unrecognized cache schema; expected results table "
                f"or {_PT1_EQUILIBRIUM_TABLE} table"
            )
        columns = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(results)").fetchall()
        }
        required = {"cache_key", "eval_spec", "result_blob", "notes"}
        missing = sorted(required - columns)
        if missing:
            raise GrindSourceGateError(
                f"{context}: results table missing columns {missing}"
            )
        rows = conn.execute(
            "SELECT cache_key, eval_spec, result_blob, notes FROM results"
        ).fetchall()

    checked_rows = 0
    vapor_active_rows = 0
    source_reports = 0

    for row in rows:
        checked_rows += 1
        row_context = f"{context}:{row['cache_key']}"
        eval_spec = _json_mapping(row["eval_spec"], f"{row_context}.eval_spec")
        _margins, result_blob = decode_result_payload(
            None,
            row["result_blob"],
        )
        notes = _json_value(row["notes"], f"{row_context}.notes")
        assert_strict_vapor_config(
            eval_spec,
            context=f"{row_context}.eval_spec",
            approved_sources=approved_sources,
            forbid_fallback_provider_id=True,
        )
        vapor_active = eval_spec_is_vapor_active(eval_spec)
        payload = {"result_blob": result_blob, "notes": notes}
        row_summary = assert_strict_vapor_result_payload(
            payload,
            context=row_context,
            require_source_report=vapor_active,
            approved_sources=approved_sources,
        )
        source_reports += int(row_summary["source_reports"])
        if vapor_active or row_summary["vapor_active"]:
            vapor_active_rows += 1
    return {
        "rows": checked_rows,
        "vapor_active_rows": vapor_active_rows,
        "source_reports": source_reports,
    }


def _sqlite_table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


def _strict_vapor_pt1_store_summary(
    conn: sqlite3.Connection,
    *,
    context: str,
    approved_sources: frozenset[str],
    strict_vapor_gate: bool,
) -> dict[str, int]:
    from simulator.reduced_real_determinism import (
        PT1PersistentStoreCorrupt,
        _pt1_row_bytes,
        _pt1_row_payload_bytes,
        _pt1_classify_table_layout,
        _pt1_table_columns,
        _sha256,
    )

    try:
        table_columns = set(
            _pt1_table_columns(
                conn,
                _PT1_EQUILIBRIUM_TABLE,
            )
        )
        _pt1_classify_table_layout(table_columns)
    except PT1PersistentStoreCorrupt as exc:
        raise GrindSourceGateError(
            f"{context}: PT-1 stored schema is corrupt: {exc}"
        ) from exc
    checksum_columns = {"key_sha256", "payload_sha256"}
    has_checksums = bool(checksum_columns & table_columns)
    selected_columns = [
        "key_hash",
        "artifact",
        "key_bytes",
        "payload_bytes",
    ]
    selected_columns.extend(sorted(checksum_columns & table_columns))
    rows = conn.execute(
        f"SELECT {', '.join(selected_columns)} "
        f"FROM {_PT1_EQUILIBRIUM_TABLE}"
    ).fetchall()
    if not strict_vapor_gate and not has_checksums:
        return {
            "rows": len(rows),
            "vapor_active_rows": 0,
            "source_reports": 0,
            "pt1_noop_rows": len(rows),
        }

    vapor_active_rows = 0
    source_reports = 0
    for stored_row in rows:
        row = dict(stored_row)
        row_context = f"{context}:{row.get('key_hash', '<missing>')}"
        try:
            if has_checksums:
                try:
                    row_hash = row.get("key_hash")
                    if not isinstance(row_hash, str):
                        raise PT1PersistentStoreCorrupt(
                            "PT-1 row has an invalid key hash"
                        )
                    key_bytes = _pt1_row_bytes(
                        row.get("key_bytes"), field="key", key_hash=row_hash
                    )
                    key_hash_from_bytes = _sha256(key_bytes)
                    if key_hash_from_bytes != row_hash or (
                        "key_sha256" in row
                        and row["key_sha256"] != key_hash_from_bytes
                    ):
                        raise PT1PersistentStoreCorrupt(
                            f"PT-1 row key hash mismatch: {row_hash}"
                        )
                    _pt1_row_payload_bytes(row, key_hash=row_hash)
                except PT1PersistentStoreCorrupt as exc:
                    raise GrindSourceGateError(
                        f"{row_context}: PT-1 stored row is corrupt"
                    ) from exc
                row_summary = None
                if strict_vapor_gate:
                    key = _json_mapping(key_bytes, f"{row_context}.key")
                    payload = _json_mapping(
                        row["payload_bytes"], f"{row_context}.payload"
                    )
                    row_summary = assert_strict_vapor_pt1_row(
                        artifact=str(row.get("artifact", "")),
                        key=key,
                        key_hash=row_hash,
                        payload=payload,
                        context=row_context,
                        approved_sources=approved_sources,
                    )
            elif strict_vapor_gate:
                key = _json_mapping(row.get("key_bytes"), f"{row_context}.key")
                payload = _json_mapping(
                    row.get("payload_bytes"), f"{row_context}.payload"
                )
                row_summary = assert_strict_vapor_pt1_row(
                    artifact=str(row.get("artifact", "")),
                    key=key,
                    payload=payload,
                    key_hash=str(row["key_hash"]),
                    context=row_context,
                    approved_sources=approved_sources,
                )
            else:
                continue
            if row_summary is not None:
                source_reports += int(row_summary["source_reports"])
                if row_summary["vapor_active"]:
                    vapor_active_rows += 1
        except GrindSourceGateError:
            raise
        except Exception as exc:
            raise GrindSourceGateError(
                f"{row_context}: PT-1 stored row is invalid"
            ) from exc
    if not strict_vapor_gate:
        return {
            "rows": len(rows),
            "vapor_active_rows": 0,
            "source_reports": 0,
            "pt1_noop_rows": len(rows),
        }
    return {
        "rows": len(rows),
        "vapor_active_rows": vapor_active_rows,
        "source_reports": source_reports,
    }


def eval_spec_is_vapor_active(eval_spec: Mapping[str, Any]) -> bool:
    campaigns = set(_campaign_strings(eval_spec))
    return any(
        campaign.startswith(VAPOR_ACTIVE_CAMPAIGN_PREFIXES)
        for campaign in campaigns
    )


def _config_blocks(
    config: Mapping[str, Any],
    context: str,
) -> list[tuple[str, Mapping[str, Any]]]:
    blocks: list[tuple[str, Mapping[str, Any]]] = [(context, config)]
    kernel = config.get("chemistry_kernel")
    if isinstance(kernel, Mapping):
        blocks.append((f"{context}.chemistry_kernel", kernel))
    setpoints = config.get("setpoints")
    if isinstance(setpoints, Mapping) and isinstance(
        setpoints.get("chemistry_kernel"),
        Mapping,
    ):
        blocks.append(
            (f"{context}.setpoints.chemistry_kernel", setpoints["chemistry_kernel"])
        )
    return blocks


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"", "0", "false", "no", "off", "none", "null"}:
            return False
        if lowered in {"1", "true", "yes", "on"}:
            return True
    return bool(value)


def _source_authority(source: Any) -> str:
    parts = str(source or "").split(":")
    if _PSEUDO_VAPOROCK_CURVE_FIT_SUFFIX in parts[1:]:
        return _PSEUDO_VAPOROCK_CURVE_FIT_SOURCE
    head = parts[0]
    if head == "builtin-vapor-pressure":
        return "builtin_authoritative"
    return head


def _is_noncertifying_vapor_extrapolation(_species: Any, source: Any) -> bool:
    """True when provenance marks a noncertifying qualification (any species).

    The head token alone is not sufficient: ``_source_authority`` keeps only
    the first colon-separated segment, so a label such as
    ``builtin_authoritative:standard_reaction_term:extrapolated_beyond_valid_range_K``
    (or ``...:out_of_gamma_domain``) would otherwise pass
    ``APPROVED_LIVE_VAPOR_SOURCES``. Range-extrapolation, gamma-domain, and
    floor-inversion suffixes must be load-bearing for every species — not
    Mg-only — or process-envelope extrapolation silently certifies ledger
    yields. Species is retained for call-site symmetry; rejection is
    token-driven today.
    """
    tokens = set(str(source or "").split(":"))
    return bool(
        tokens
        & {
            "pure_component_extrapolated",
            "extrapolated_beyond_valid_range_K",
            "melt_dissociation_pO2_floor_inverted_through_mass_action",
            "source_activity_floored",
            "out_of_gamma_domain",
        }
    )


# Back-compat alias for any external importers of the Mg-named helper.
_is_noncertifying_mg_extrapolation = _is_noncertifying_vapor_extrapolation


def _summary_count(item: Any) -> int:
    if isinstance(item, Mapping):
        item = item.get("count", 0)
    try:
        return int(item or 0)
    except (TypeError, ValueError):
        return 0


def _source_reports(payload: Any) -> list[Mapping[str, Any]]:
    reports: list[Mapping[str, Any]] = []
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            if key == "vapor_pressure_source_report" and isinstance(value, Mapping):
                reports.append(value)
            else:
                reports.extend(_source_reports(value))
    elif isinstance(payload, Sequence) and not isinstance(payload, (str, bytes, bytearray)):
        for value in payload:
            reports.extend(_source_reports(value))
    return reports


def _kernel_fallback_path(payload: Any, path: str = "$") -> str | None:
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            child_path = f"{path}.{key}"
            if key == "kernel_fallback_used":
                return child_path
            found = _kernel_fallback_path(value, child_path)
            if found is not None:
                return found
    elif isinstance(payload, Sequence) and not isinstance(payload, (str, bytes, bytearray)):
        for index, value in enumerate(payload):
            found = _kernel_fallback_path(value, f"{path}[{index}]")
            if found is not None:
                return found
    return None


def _fallback_provider_id_path(
    payload: Any,
    path: str = "$",
) -> tuple[str, str] | None:
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            child_path = f"{path}.{key}"
            if _provider_id_key(key) and _fallback_provider_value(value):
                return child_path, str(value)
            found = _fallback_provider_id_path(value, child_path)
            if found is not None:
                return found
    elif isinstance(payload, Sequence) and not isinstance(payload, (str, bytes, bytearray)):
        for index, value in enumerate(payload):
            found = _fallback_provider_id_path(value, f"{path}[{index}]")
            if found is not None:
                return found
    return None


def _provider_id_key(key: Any) -> bool:
    text = str(key)
    return text == "vapor_pressure_fallback_provider_id"


def _fallback_provider_value(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    authority = _source_authority(value).strip().lower()
    return "fallback" in authority


def _provider_id_policy_violation_path(
    payload: Any,
    approved_sources: frozenset[str],
    path: str = "$",
) -> tuple[str, str] | None:
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            child_path = f"{path}.{key}"
            if str(key) == "vapor_pressure_provider_id" and isinstance(value, str):
                if _source_authority(value) not in approved_sources:
                    return child_path, value
            found = _provider_id_policy_violation_path(
                value, approved_sources, child_path
            )
            if found is not None:
                return found
    elif isinstance(payload, Sequence) and not isinstance(payload, (str, bytes, bytearray)):
        for index, value in enumerate(payload):
            found = _provider_id_policy_violation_path(
                value, approved_sources, f"{path}[{index}]"
            )
            if found is not None:
                return found
    return None


def _json_mapping(raw: Any, context: str) -> Mapping[str, Any]:
    value = _json_value(raw, context)
    if not isinstance(value, Mapping):
        raise GrindSourceGateError(f"{context}: expected JSON mapping")
    return value


def _json_value(raw: Any, context: str) -> Any:
    if raw is None:
        return None
    try:
        if isinstance(raw, (dict, list)):
            return raw
        if isinstance(raw, (bytes, bytearray, memoryview)):
            raw = bytes(raw).decode("utf-8")
        return json.loads(str(raw))
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise GrindSourceGateError(f"{context}: invalid JSON") from exc


def _campaign_strings(eval_spec: Mapping[str, Any]) -> set[str]:
    campaigns: set[str] = set()
    for key in ("campaign", "target_maturity", "target_provenance", "lab_schedule"):
        campaigns.update(_collect_campaign_strings(eval_spec.get(key)))
    campaigns.update(_collect_campaign_strings(eval_spec.get("runtime_campaign_overrides")))
    return {campaign for campaign in campaigns if campaign}


def _collect_campaign_strings(value: Any) -> set[str]:
    campaigns: set[str] = set()
    if isinstance(value, str):
        campaigns.add(value)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            key_text = str(key)
            if key_text.startswith(VAPOR_ACTIVE_CAMPAIGN_PREFIXES):
                campaigns.add(key_text)
            if "campaign" in key_text.lower():
                campaigns.update(_collect_campaign_strings(item))
            elif isinstance(item, Mapping):
                campaigns.update(_collect_campaign_strings(item))
            elif isinstance(item, Sequence) and not isinstance(item, (str, bytes, bytearray)):
                campaigns.update(_collect_campaign_strings(item))
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for item in value:
            campaigns.update(_collect_campaign_strings(item))
    return campaigns
