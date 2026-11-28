"""Diagnostic per-species phase/activity context.

Phase 0 is deliberately read-only: callers may log this result, but must not
use it to alter chemistry until the consumer migration gate is opened.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from ..melt_regime import (
    MeltRegime,
    liquid_fraction_invalidity,
    melt_regime,
)
from ..engine_cache import (
    ENGINE_CHEMISTRY_VERSION,
    chemistry_versions,
    chemistry_versions_json,
    _grid_output_chemistry_versions,
)
from ..scalar_boundary import is_declared_real_scalar, require_finite_float

LIQUIDUS_MATCH_TOLERANCE_C = 0.05
COMPOSITION_MATCH_EPS = 1.0e-6
MAX_COMPOSITION_DISTANCE = 0.05
CONTROL_MATCH_TOLERANCE = 0.05
DEFAULT_GRIND_CACHE = Path("docs-private/recipe-db/grind-accumulator.db")

# Read-only lookup cannot CREATE INDEX (mode=ro). GridCacheWriter emits
# idx_alphamelts_outputs_versioned_phase_context_liquidus and
# idx_alphamelts_outputs_versioned_phase_context_isothermal; queries remain correct
# if those indexes are absent.
# Keyed by (resolved path, thread ident): sqlite3 defaults to
# check_same_thread=True, and the web runtime starts each run on a new
# native thread (socketio.start_background_task). A process-global
# connection is a ProgrammingError on the next thread and a close() leak
# when discard runs from a foreign thread.
# Entries are not reaped on thread death. Thread idents recycle, so
# retention is roughly historical peak concurrency × distinct paths,
# held until process exit (or _close_grind_cache_connections). A
# handful of fds + page-cache in the web runtime; it would matter if a
# process kept a large peak of concurrent run threads against a
# multi-GB accumulator.
_READONLY_CONNECTIONS: dict[tuple[str, int], tuple[int, sqlite3.Connection]] = {}


class InvalidLiquidFractionError(ValueError):
    """Raised when a supplied liquid fraction is outside its contract."""


def PhaseContext(
    T: float,
    P: float,
    composition: Mapping[str, float],
    fO2: float,
    *,
    molar_masses: Mapping[str, float],
    scalar_liquid_fraction: float | None = None,
    verified_scalar_source: str | None = None,
    grind_cache_path: str | Path | None = None,
    liquidus_temperature_C: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Return diagnostic phase context using the legacy public call shape."""
    return _phase_context(
        T,
        P,
        composition,
        fO2,
        molar_masses=molar_masses,
        scalar_liquid_fraction=scalar_liquid_fraction,
        verified_scalar_source=verified_scalar_source,
        grind_cache_path=grind_cache_path,
        liquidus_temperature_C=liquidus_temperature_C,
        producer_chemistry_versions=chemistry_versions(
            ENGINE_CHEMISTRY_VERSION
        ),
    )


def _phase_context(
    T: float,
    P: float,
    composition: Mapping[str, float],
    fO2: float,
    *,
    molar_masses: Mapping[str, float],
    scalar_liquid_fraction: float | None = None,
    verified_scalar_source: str | None = None,
    grind_cache_path: str | Path | None = None,
    liquidus_temperature_C: float | None = None,
    producer_chemistry_versions: Mapping[str, int] | None,
) -> dict[str, dict[str, Any]]:
    """Return phase/activity context for each positive-composition species.

    Tier 1 reads the grind accumulator. Epoch-1 rows are eligible only when
    ``T`` matches their engine liquidus; they never support an isothermal
    assemblage claim. Epoch-2 isothermal retrieval remains fail-closed until
    those rows exist. Tier 2 consumes the caller's already-resolved scalar
    liquid fraction. Its source defaults to caller-supplied unless the caller
    verifies a stronger provenance label. Tier 3 is an explicitly labelled
    unity fallback. Molar masses are injected to keep this helper a leaf.
    """

    temperature_C = require_finite_float(T, "T")
    pressure_bar = require_finite_float(P, "P")
    fO2_log = require_finite_float(fO2, "fO2")
    scalar = _caller_fraction(scalar_liquid_fraction)
    composition_mol = _positive_composition(composition)
    if not composition_mol:
        return {}

    cache_path = Path(grind_cache_path or DEFAULT_GRIND_CACHE)
    cache_result, cache_provenance = _grind_cache_lookup(
        cache_path,
        temperature_C=temperature_C,
        pressure_bar=pressure_bar,
        composition_mol=composition_mol,
        fO2_log=fO2_log,
        liquidus_temperature_C=liquidus_temperature_C,
        producer_chemistry_versions=producer_chemistry_versions,
    )
    if cache_result is not None:
        selected_provenance = {
            "schema": "phase_context_provenance_v1",
            "selected_tier": "grind_cache_assemblage",
            "diagnostic_only": True,
            "behavioral_authority": False,
            "fO2_authority": "caller_supplied_existing_gate",
            "grind_cache": cache_provenance,
        }
        return _cache_species_context(
            composition_mol,
            cache_result,
            selected_provenance,
            molar_masses,
        )

    if scalar is not None:
        provenance = {
            "schema": "phase_context_provenance_v1",
            "selected_tier": "kress_scalar_liquid_fraction",
            "diagnostic_only": True,
            "behavioral_authority": False,
            "fO2_authority": "caller_supplied_existing_gate",
            "scalar_source": (
                verified_scalar_source or "caller_supplied_liquid_fraction"
            ),
            "grind_cache": cache_provenance,
        }
        return {
            species: _species_record(
                scalar,
                activity_basis="existing_gamma_x_activity_basis",
                provenance=provenance,
            )
            for species in composition_mol
        }

    provenance = {
        "schema": "phase_context_provenance_v1",
        "selected_tier": "labeled_unity_fallback",
        "diagnostic_only": True,
        "behavioral_authority": False,
        "fO2_authority": "caller_supplied_existing_gate",
        "grind_cache": cache_provenance,
        "fallback_reason": "no_resolved_scalar_liquid_fraction",
    }
    return {
        species: _species_record(
            1.0,
            activity_basis="unity_assumption",
            provenance=provenance,
        )
        for species in composition_mol
    }


def _grind_cache_lookup(
    path: Path,
    *,
    temperature_C: float,
    pressure_bar: float,
    composition_mol: Mapping[str, float],
    fO2_log: float,
    liquidus_temperature_C: float | None,
    producer_chemistry_versions: Mapping[str, int] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    if path.is_file():
        try:
            resolved_path = str(path.resolve())
            data_version = _grind_cache_data_version(path)
            version_items = tuple(
                sorted(
                    (str(producer), int(version))
                    for producer, version in (
                        producer_chemistry_versions or {}
                    ).items()
                )
            )
            producer_version_stamps = (
                _cached_current_producer_chemistry_version_stamps(
                    resolved_path, data_version, version_items
                )
            )
        except (OSError, sqlite3.Error) as exc:
            _discard_grind_cache_connection(path)
            return None, {
                "source": "grind-accumulator.db",
                "path": str(path),
                "status": "unavailable",
                "reason": f"grind_cache_read_failed:{type(exc).__name__}",
            }
        return _cached_grind_cache_lookup(
            resolved_path,
            data_version,
            producer_version_stamps,
            temperature_C,
            pressure_bar,
            tuple(sorted(composition_mol.items())),
            fO2_log,
            liquidus_temperature_C,
        )
    return _uncached_grind_cache_lookup(
        path,
        temperature_C=temperature_C,
        pressure_bar=pressure_bar,
        composition_mol=composition_mol,
        fO2_log=fO2_log,
        liquidus_temperature_C=liquidus_temperature_C,
        producer_chemistry_version_stamps=(),
    )


@lru_cache(maxsize=128)
def _cached_current_producer_chemistry_version_stamps(
    resolved_path: str,
    _data_version: tuple[int, int, int],
    current_version_items: tuple[tuple[str, int], ...],
) -> tuple[str, ...]:
    connection = _grind_cache_readonly_connection(Path(resolved_path))
    return _current_producer_chemistry_version_stamps(
        connection, dict(current_version_items)
    )


def _current_producer_chemistry_version_stamps(
    connection: sqlite3.Connection,
    current_versions: Mapping[str, int],
) -> tuple[str, ...]:
    try:
        rows = connection.execute(
            "SELECT DISTINCT o.engine_mode, "
            "g.vapor_pressure_provider_selection, "
            "o.generic_vapor_pressures_source_json "
            "FROM alphamelts_outputs_versioned o "
            "JOIN grid_keys g ON g.id = o.grid_key_id"
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc) or "no such column" in str(exc):
            return ()
        raise
    stamps: set[str] = set()
    for row in rows:
        try:
            sources = json.loads(row[2]) if row[2] else None
            required_versions = _grid_output_chemistry_versions(
                str(row[0]), str(row[1]), sources
            )
        except (TypeError, ValueError):
            continue
        producers = tuple(sorted(required_versions))
        if not producers or any(producer not in current_versions for producer in producers):
            continue
        if any(
            int(current_versions[producer]) != int(required_versions[producer])
            for producer in producers
        ):
            continue
        stamps.add(chemistry_versions_json(producers))
    return tuple(sorted(stamps))


def _grind_cache_data_version(path: Path) -> tuple[int, int, int]:
    """Version stamp for the grind cache that can SEE a live WAL commit.

    b-289. The grind accumulator runs in WAL mode with synchronous=NORMAL, so a
    writer that commits while staying open appends to ``<db>-wal`` and does NOT
    touch the main file's mtime. A cache keyed on the main mtime alone therefore
    cannot invalidate, while the committed row is already visible to any query --
    measured: main mtime unchanged, -wal present, a fresh connection returns the
    row.

    The damage is a cached MISS. A long-lived web or background process asks for
    a grid point before the writer has produced it, caches the refusal, and keeps
    serving that refusal after the row exists. The producer is stranded until
    checkpoint, LRU eviction, or an explicit cache clear.

    Three components, each earning its place:
      main mtime  -- checkpoints and non-WAL writes land here
      wal mtime   -- ordinary WAL commits land here
      wal size    -- two commits inside one mtime tick still move the size
    A missing -wal (non-WAL mode, or fully checkpointed) reports (0, 0), which is
    a stable stamp rather than an error.
    """

    main_mtime_ns = path.stat().st_mtime_ns
    try:
        wal_stat = Path(str(path) + "-wal").stat()
    except OSError:
        return (main_mtime_ns, 0, 0)
    return (main_mtime_ns, wal_stat.st_mtime_ns, wal_stat.st_size)


@lru_cache(maxsize=512)
def _cached_grind_cache_lookup(
    path: str,
    _data_version: tuple[int, int, int],
    producer_chemistry_version_stamps: tuple[str, ...],
    temperature_C: float,
    pressure_bar: float,
    composition_items: tuple[tuple[str, float], ...],
    fO2_log: float,
    liquidus_temperature_C: float | None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    return _uncached_grind_cache_lookup(
        Path(path),
        temperature_C=temperature_C,
        pressure_bar=pressure_bar,
        composition_mol=dict(composition_items),
        fO2_log=fO2_log,
        liquidus_temperature_C=liquidus_temperature_C,
        producer_chemistry_version_stamps=producer_chemistry_version_stamps,
    )


def _uncached_grind_cache_lookup(
    path: Path,
    *,
    temperature_C: float,
    pressure_bar: float,
    composition_mol: Mapping[str, float],
    fO2_log: float,
    liquidus_temperature_C: float | None,
    producer_chemistry_versions: Mapping[str, int] | None = None,
    producer_chemistry_version_stamps: tuple[str, ...] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    provenance: dict[str, Any] = {
        "source": "grind-accumulator.db",
        "path": str(path),
        "epoch_1_scope": "liquidus_surface_only",
        "isothermal_status": "empty_pending_epoch_2_regrind",
    }
    if not path.is_file():
        provenance.update(status="unavailable", reason="grind_cache_missing")
        return None, provenance

    diagnostic_candidates: list[sqlite3.Row] = []
    try:
        connection = _grind_cache_readonly_connection(path)
        versioned_output_exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'alphamelts_outputs_versioned'"
        ).fetchone() is not None
        max_epoch = _max_engine_epoch(
            str(path.resolve()), _grind_cache_data_version(path)
        )
        liquidus_hint = (
            None
            if liquidus_temperature_C is None
            else require_finite_float(
                liquidus_temperature_C, "liquidus_temperature_C"
            )
        )
        off_liquidus_request = (
            liquidus_hint is not None
            and abs(temperature_C - liquidus_hint)
            > LIQUIDUS_MATCH_TOLERANCE_C
        )
        if versioned_output_exists:
            if producer_chemistry_version_stamps is None:
                producer_chemistry_version_stamps = (
                    _current_producer_chemistry_version_stamps(
                        connection, producer_chemistry_versions or {}
                    )
                )
        else:
            producer_chemistry_version_stamps = ()
        database_id = _metadata_value(connection, "database_id")
        if database_id:
            provenance["database_id"] = database_id
        if max_epoch >= 2:
            provenance["isothermal_status"] = "available_epoch_2"
        candidates = (
            _candidate_rows(
                connection,
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                include_isothermal=max_epoch >= 2,
                producer_chemistry_version_stamps=producer_chemistry_version_stamps,
            )
            if versioned_output_exists
            else []
        )
        if off_liquidus_request:
            refused_epoch_1 = sum(
                int(row["engine_epoch"]) == 1 for row in candidates
            )
            candidates = [
                row
                for row in candidates
                if int(row["engine_epoch"]) != 1
            ]
            provenance.update(
                epoch_1_candidate_status="refused_off_liquidus_request",
                epoch_1_candidates_refused=refused_epoch_1,
                liquidus_temperature_C=liquidus_hint,
            )
        if not candidates:
            legacy_exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'alphamelts_outputs'"
            ).fetchone() is not None
            if legacy_exists:
                diagnostic_candidates.extend(
                    _candidate_rows(
                        connection,
                        temperature_C=temperature_C,
                        pressure_bar=pressure_bar,
                        fO2_log=fO2_log,
                        include_isothermal=True,
                        producer_chemistry_version_stamps=None,
                        output_table="alphamelts_outputs",
                        include_producer_stamp=False,
                    )
                )
        if not candidates and versioned_output_exists:
            diagnostic_candidates.extend(
                _candidate_rows(
                    connection,
                    temperature_C=temperature_C,
                    pressure_bar=pressure_bar,
                    fO2_log=fO2_log,
                    include_isothermal=max_epoch >= 2,
                    producer_chemistry_version_stamps=None,
                )
            )
            if off_liquidus_request:
                diagnostic_candidates = [
                    row
                    for row in diagnostic_candidates
                    if int(row["engine_epoch"]) != 1
                ]
    except (OSError, sqlite3.Error) as exc:
        _discard_grind_cache_connection(path)
        provenance.update(
            status="unavailable",
            reason=f"grind_cache_read_failed:{type(exc).__name__}",
        )
        return None, provenance

    if not candidates:
        if diagnostic_candidates:
            unstamped = any(
                not _is_chemistry_version_stamp(row["producer_chemistry_versions_json"])
                for row in diagnostic_candidates
            )
            provenance.update(
                status="refused",
                reason=(
                    "producer_chemistry_version_unstamped"
                    if unstamped
                    else "producer_chemistry_version_stale"
                ),
                ineligible_chemistry_version_rows=len(diagnostic_candidates),
            )
            return None, provenance
        reasons = []
        if off_liquidus_request:
            reasons.append("off_liquidus_request")
        reasons.append("no_applicable_assemblage")
        if (
            provenance["isothermal_status"]
            == "empty_pending_epoch_2_regrind"
        ):
            reasons.append("isothermal_tier_empty_pending_epoch_2_regrind")
        provenance.update(
            status="refused",
            reason=";".join(reasons),
        )
        return None, provenance

    query_fraction = _mole_fractions(composition_mol)
    scored: list[tuple[float, int, sqlite3.Row]] = []
    for row in candidates:
        candidate_composition = _json_mapping(row["composition_mol_json"])
        distance = _composition_distance(
            query_fraction,
            _mole_fractions(candidate_composition),
        )
        scored.append((distance, int(row["id"]), row))
    distance, _row_id, selected = min(scored, key=lambda item: (item[0], item[1]))
    if distance > MAX_COMPOSITION_DISTANCE:
        provenance.update(
            status="refused",
            reason="nearest_composition_outside_t171_distance_gate",
            composition_distance=distance,
        )
        return None, provenance

    execution_scope = str(selected["execution_scope"])
    provenance.update(
        status="selected",
        retrieval=(
            "exact" if distance <= COMPOSITION_MATCH_EPS else "nearest"
        ),
        composition_distance=distance,
        output_id=int(selected["id"]),
        engine_epoch=int(selected["engine_epoch"]),
        execution_scope=execution_scope,
        executed_temperature_C=float(selected["applicable_temperature_C"]),
        requested_temperature_C=temperature_C,
    )
    return dict(selected), provenance


def _is_chemistry_version_stamp(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        recorded = json.loads(value)
    except (TypeError, ValueError):
        return False
    return isinstance(recorded, dict) and bool(recorded)


@lru_cache(maxsize=8)
def _max_engine_epoch(path: str, _data_version: tuple[int, int, int]) -> int:
    connection = _grind_cache_readonly_connection(Path(path))
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' "
        "AND name = 'alphamelts_outputs_versioned'"
    ).fetchone() is None:
        return 0
    row = connection.execute(
        "SELECT MAX(engine_epoch) FROM alphamelts_outputs_versioned"
    ).fetchone()
    return int(row[0] or 0)


def _readonly_connection_key(resolved: str) -> tuple[str, int]:
    return (resolved, threading.get_ident())


def _grind_cache_readonly_connection(path: Path) -> sqlite3.Connection:
    """Reuse one mode=ro SQLite connection per resolved path and thread."""
    resolved = str(path.resolve())
    key = _readonly_connection_key(resolved)
    # b-289: deliberately the MAIN mtime only, NOT the WAL-aware stamp the two
    # data caches above use. Same syntactic shape, opposite requirement.
    # Measured: a read-only connection opened BEFORE a WAL commit still returns
    # the new row, because each autocommit execute() starts a fresh read
    # transaction. So this cache does not go stale on a WAL append, and keying it
    # on the WAL would rebuild the connection on every write for no benefit.
    # Its job is to notice the FILE being replaced, which does move the main
    # mtime. Do not "unify" these three call sites.
    mtime_ns = path.stat().st_mtime_ns
    cached = _READONLY_CONNECTIONS.get(key)
    if cached is not None and cached[0] == mtime_ns:
        return cached[1]
    connection = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    if cached is not None:
        try:
            cached[1].close()
        except sqlite3.Error:
            pass
    _READONLY_CONNECTIONS[key] = (mtime_ns, connection)
    return connection


def _close_grind_cache_connections() -> None:
    for key in list(_READONLY_CONNECTIONS):
        _mtime_ns, connection = _READONLY_CONNECTIONS.pop(key)
        try:
            connection.close()
        except sqlite3.Error:
            pass
    _cached_current_producer_chemistry_version_stamps.cache_clear()


def _discard_grind_cache_connection(path: Path) -> None:
    try:
        resolved = str(path.resolve())
    except OSError:
        return
    cached = _READONLY_CONNECTIONS.pop(
        _readonly_connection_key(resolved), None
    )
    if cached is None:
        return
    try:
        cached[1].close()
    except sqlite3.Error:
        pass


def _metadata_value(connection: sqlite3.Connection, key: str) -> str | None:
    try:
        row = connection.execute(
            "SELECT value FROM metadata WHERE key = ?", (key,)
        ).fetchone()
    except sqlite3.Error:
        return None
    return None if row is None else str(row[0])


def _sargable_bounds(center: float, tolerance: float) -> tuple[float, float]:
    """Inclusive BETWEEN range that cannot exclude a residual-accepted row.

    Residual authority is always ``ABS(x - center) <= tolerance`` (IEEE-754
    binary64, the pre-t735 predicate). BETWEEN is only an indexable
    over-approximation; extra rows are legal and the residual rejects them.

    Proof that the range cannot exclude a residual-accepted finite x.
    Residual accept means ``|fl(x - center)| <= τ``. Round-to-nearest
    gives ``|x - center| <= τ + 0.5 ulp(fl(x - center))``. Because
    ``math.ulp`` is nondecreasing in magnitude, ``|fl(x - center)| <= τ``
    implies ``ulp(fl(x - center)) <= ulp(τ)``, so
    ``x ∈ [center - τ - 0.5 ulp(τ), center + τ + 0.5 ulp(τ)]``.

    Those real endpoints are not computed exactly. ``fl(center ± τ)``
    errs by at most 0.5 ulp of the *computed endpoint*. When
    ``center ± τ`` cancels, that ulp is far smaller than ``ulp(τ)`` —
    the scale of the residual subtraction. One ULP of the cancelled
    endpoint is not an over-approx of the residual (counterexample:
    stored ``1e-18``, center ``-0.05``, τ ``0.05``; ``nextafter(0, +∞)``
    is ``5e-324``, residual still equals ``0.05``). Expanding by a full
    ``ulp(τ)`` covers the residual's rounding interval; one ``nextafter``
    of the computed endpoint covers inward rounding of the endpoint
    itself. Hence every residual-accepted x satisfies
    ``lo <= x <= hi``, so BETWEEN cannot drop a row the residual would
    keep. Overflow of an endpoint widens to ``±inf``. Underflow stays
    on the subnormal lattice and widens by one ``nextafter`` step.
    """
    unit = math.ulp(tolerance)
    return (
        math.nextafter((center - tolerance) - unit, float("-inf")),
        math.nextafter((center + tolerance) + unit, float("inf")),
    )


def _candidate_rows(
    connection: sqlite3.Connection,
    *,
    temperature_C: float,
    pressure_bar: float,
    fO2_log: float,
    include_isothermal: bool,
    producer_chemistry_version_stamps: tuple[str, ...] | None = (),
    output_table: str = "alphamelts_outputs_versioned",
    include_producer_stamp: bool = True,
) -> list[sqlite3.Row]:
    if producer_chemistry_version_stamps == ():
        return []
    # |x - t| <= tol  <=>  t - tol <= x <= t + tol
    #                 <=>  x BETWEEN t - tol AND t + tol
    # on the reals (closed interval; SQLite BETWEEN is inclusive). ABS(col - ?)
    # is not sargable. BETWEEN on the raw column (epoch-2:
    # o.generic_temperature_C) or the epoch-1 applicable temperature
    # COALESCE(alpha_liquidus_T_C, generic_liquidus_T_C) can use
    # idx_alphamelts_outputs_versioned_phase_context_liquidus /
    # idx_alphamelts_outputs_versioned_phase_context_isothermal when present.
    # IEEE-754: abs(x - t) <= tol is not bit-identical to x BETWEEN t-tol AND
    # t+tol (e.g. abs(-9.0 - (-9.05)) = 0.05000000000000071 > 0.05). BETWEEN
    # is therefore applied to the over-approx from _sargable_bounds (ulp(τ)
    # plus one nextafter — not one ULP of the computed endpoint, which fails
    # when center±τ cancels); the residual ABS predicates are the pre-t735
    # authority and keep the candidate set identical. Lookup is mode=ro so
    # it must not CREATE INDEX; GridCacheWriter emits those indexes. Missing
    # indexes change timing, not which row is selected.
    # No LIMIT: the caller scores every surviving row by composition distance
    # and drops epoch-1 rows after the query on an off-liquidus request.
    # LIMIT 1 on the temperature ORDER BY would change the selected physics row.
    temperature_lo, temperature_hi = _sargable_bounds(
        temperature_C, LIQUIDUS_MATCH_TOLERANCE_C
    )
    pressure_lo, pressure_hi = _sargable_bounds(
        pressure_bar, CONTROL_MATCH_TOLERANCE
    )
    fo2_lo, fo2_hi = _sargable_bounds(fO2_log, CONTROL_MATCH_TOLERANCE)
    producer_stamp_column = (
        "o.producer_chemistry_versions_json"
        if include_producer_stamp
        else "NULL"
    )
    common_select = """
        SELECT o.id, o.engine_epoch, g.composition_mol_json,
               {producer_stamp_column} AS producer_chemistry_versions_json,
               o.generic_liquid_fraction, o.generic_phase_masses_kg_json,
               o.generic_liquid_composition_wt_pct_json,
               o.generic_activity_coefficients_json,
               {temperature_column} AS applicable_temperature_C,
               {scope_literal} AS execution_scope
          FROM {output_table} o
          JOIN grid_keys g ON g.id = o.grid_key_id
         WHERE o.status = 'ok'
           AND o.status_kind = 'success'
           AND o.generic_phase_assemblage_available = 1
           AND g.artifact_kind = 'equilibrium'
           AND o.engine_epoch {epoch_predicate}
           AND {temperature_column} BETWEEN ? AND ?
           AND ABS({temperature_column} - ?) <= ?
           AND g.pressure_bar BETWEEN ? AND ?
           AND ABS(g.pressure_bar - ?) <= ?
           AND g.fO2_log BETWEEN ? AND ?
           AND ABS(g.fO2_log - ?) <= ?
           {producer_version_filter}
         ORDER BY ABS({temperature_column} - ?), o.id
    """
    if producer_chemistry_version_stamps is None:
        producer_version_filter = ""
        version_parameters: tuple[str, ...] = ()
    else:
        producer_version_placeholders = ",".join(
            "?" for _ in producer_chemistry_version_stamps
        )
        producer_version_filter = (
            "AND o.producer_chemistry_versions_json "
            f"IN ({producer_version_placeholders})"
        )
        version_parameters = producer_chemistry_version_stamps
    params = (
        temperature_lo,
        temperature_hi,
        temperature_C,
        LIQUIDUS_MATCH_TOLERANCE_C,
        pressure_lo,
        pressure_hi,
        pressure_bar,
        CONTROL_MATCH_TOLERANCE,
        fo2_lo,
        fo2_hi,
        fO2_log,
        CONTROL_MATCH_TOLERANCE,
        *version_parameters,
        temperature_C,
    )
    rows: list[sqlite3.Row] = []
    if include_isothermal:
        rows.extend(
            connection.execute(
                common_select.format(
                    temperature_column="o.generic_temperature_C",
                    scope_literal="'isothermal_epoch_2'",
                    epoch_predicate=">= 2",
                    producer_version_filter=producer_version_filter,
                    output_table=output_table,
                    producer_stamp_column=producer_stamp_column,
                ),
                params,
            ).fetchall()
        )
    rows.extend(
        connection.execute(
            common_select.format(
                temperature_column=(
                    "COALESCE(o.alpha_liquidus_T_C, "
                    "o.generic_liquidus_T_C)"
                ),
                scope_literal="'liquidus_surface_epoch_1'",
                epoch_predicate="= 1",
                producer_version_filter=producer_version_filter,
                output_table=output_table,
                producer_stamp_column=producer_stamp_column,
            ),
            params,
        ).fetchall()
    )
    return rows


def _cache_species_context(
    composition_mol: Mapping[str, float],
    row: Mapping[str, Any],
    provenance: Mapping[str, Any],
    molar_masses: Mapping[str, float],
) -> dict[str, dict[str, Any]]:
    phase_masses = _json_mapping(row.get("generic_phase_masses_kg_json"))
    liquid_mass = sum(
        float(mass)
        for phase_name, mass in phase_masses.items()
        if str(phase_name).strip().lower().startswith("liquid")
    )
    total_phase_mass = sum(phase_masses.values())
    # All-liquid shortcut applies ONLY when the assemblage is genuinely
    # single-phase liquid: any POSITIVE non-liquid phase mass (even a trace
    # crystal) means partitioning is real and must go through the
    # reconstruction path below. Numerical tolerance would silently absorb
    # trace solids (a 5e-11 kg crystal in 0.1 kg melt is a physical phase,
    # not float noise) — the engine writes exact zeros for absent phases,
    # so exact comparison is the honest test.
    non_liquid_mass = sum(
        float(mass)
        for phase_name, mass in phase_masses.items()
        if not str(phase_name).strip().lower().startswith("liquid")
    )
    if (
        total_phase_mass > 0.0
        and liquid_mass > 0.0
        and non_liquid_mass == 0.0
    ):
        return {
            species: _species_record(
                1.0,
                activity_basis="existing_gamma_x_activity_basis",
                provenance=provenance,
            )
            for species in composition_mol
        }

    bulk_mass = {
        species: amount * float(molar_masses.get(species, 0.0) or 0.0)
        for species, amount in composition_mol.items()
    }
    liquid_wt_pct = _json_mapping(
        row.get("generic_liquid_composition_wt_pct_json")
    )
    scalar = _optional_fraction(row.get("generic_liquid_fraction"))
    if scalar is None:
        scalar = 0.0

    total_bulk_mass = sum(bulk_mass.values())
    mass_scale = (
        total_phase_mass / total_bulk_mass
        if total_bulk_mass > 0.0 and total_phase_mass > 0.0
        else 1.0
    )
    fe_species = ("FeO", "Fe2O3")
    bulk_fe_cation_mol = mass_scale * sum(
        composition_mol.get(species, 0.0) * (2.0 if species == "Fe2O3" else 1.0)
        for species in fe_species
    )
    liquid_fe_cation_mol = sum(
        (
            liquid_mass
            * float(liquid_wt_pct.get(species, 0.0) or 0.0)
            / 100.0
            / float(molar_masses.get(species, 1.0))
            * (2.0 if species == "Fe2O3" else 1.0)
        )
        for species in fe_species
    )
    fe_liquid_fraction = (
        max(0.0, min(1.0, liquid_fe_cation_mol / bulk_fe_cation_mol))
        if bulk_fe_cation_mol > 0.0
        else None
    )

    result: dict[str, dict[str, Any]] = {}
    for species in composition_mol:
        species_bulk_mass = bulk_mass.get(species, 0.0) * mass_scale
        if species_bulk_mass > 0.0 and liquid_mass > 0.0:
            liquid_species_mass = liquid_mass * float(
                liquid_wt_pct.get(species, 0.0) or 0.0
            ) / 100.0
            liquid_fraction = max(
                0.0, min(1.0, liquid_species_mass / species_bulk_mass)
            )
        else:
            liquid_fraction = scalar
        species_provenance = dict(provenance)
        if species in fe_species and fe_liquid_fraction is not None:
            liquid_fraction = fe_liquid_fraction
            species_provenance["coupled_fe_cation_basis"] = True
        result[species] = _species_record(
            liquid_fraction,
            activity_basis="existing_gamma_x_activity_basis",
            provenance=species_provenance,
        )
    return result


def _species_record(
    liquid_fraction: float,
    *,
    activity_basis: str,
    provenance: Mapping[str, Any],
) -> dict[str, Any]:
    regime = melt_regime(liquid_fraction=liquid_fraction, epsilon=0.0)
    phase = {
        MeltRegime.FROZEN: "solid",
        MeltRegime.PARTIAL: "mixed",
        MeltRegime.MOLTEN: "liquid",
    }[regime]
    return {
        "phase": phase,
        "activity_basis": activity_basis,
        "liquid_fraction": float(liquid_fraction),
        "provenance": dict(provenance),
    }


def _positive_composition(composition: Mapping[str, float]) -> dict[str, float]:
    cleaned: dict[str, float] = {}
    for species, raw_amount in composition.items():
        amount = require_finite_float(
            raw_amount, f"composition[{species!r}]"
        )
        if amount > 0.0:
            cleaned[str(species)] = amount
    return cleaned


def _mole_fractions(composition: Mapping[str, float]) -> dict[str, float]:
    total = sum(float(value) for value in composition.values())
    if total <= 0.0:
        return {}
    return {species: float(value) / total for species, value in composition.items()}


def _composition_distance(
    left: Mapping[str, float],
    right: Mapping[str, float],
) -> float:
    species = set(left) | set(right)
    return math.sqrt(
        sum((float(left.get(name, 0.0)) - float(right.get(name, 0.0))) ** 2
            for name in sorted(species))
    )


def _json_mapping(value: Any) -> dict[str, float]:
    if isinstance(value, Mapping):
        return {str(key): float(raw) for key, raw in value.items()}
    if value in (None, ""):
        return {}
    parsed = json.loads(str(value))
    if not isinstance(parsed, Mapping):
        return {}
    return {str(key): float(raw) for key, raw in parsed.items()}


def _optional_fraction(value: Any) -> float | None:
    if value is None:
        return None
    if not is_declared_real_scalar(value, allow_numeric_str=True):
        return None
    try:
        fraction = float(value)
    except (TypeError, ValueError):
        return None
    if liquid_fraction_invalidity(fraction) is not None:
        return None
    return fraction


def _caller_fraction(value: Any) -> float | None:
    if value is None:
        return None
    try:
        if not is_declared_real_scalar(value, allow_numeric_str=True):
            raise TypeError
        fraction = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise InvalidLiquidFractionError(
            "scalar_liquid_fraction must be within [0, 1]"
        ) from exc
    if liquid_fraction_invalidity(fraction) is not None:
        raise InvalidLiquidFractionError(
            f"scalar_liquid_fraction must be within [0, 1]; got {value!r}"
        )
    return fraction


__all__ = ["InvalidLiquidFractionError", "PhaseContext"]
