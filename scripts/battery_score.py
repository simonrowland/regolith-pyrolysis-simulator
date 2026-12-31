#!/usr/bin/env python3
"""Score the v2.1 battery store against the explicit all-engine set.

Writes data/battery/residuals.jsonl (generated), data/battery/score-summary.json,
and data/battery/score-report.md.
Filtered runs write their residuals, summary, report and compilation comparisons
under data/battery/subsets/<filter-hash>/ instead of replacing those files.
Pins are an independent baseline (data/battery/pins.yaml) and are never
regenerated from residuals.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from simulator.battery.migrate import (  # noqa: E402
    canonicalize_rail,
    iter_observation_store_paths,
)
from simulator.battery.compilation_tier import (  # noqa: E402
    _load_compilation_comparison_rows,
    _load_battery_compilation_comparisons,
    _write_compilation_comparisons_jsonl,
    is_nasa9_fit_row,
)
from simulator.battery.pins import (  # noqa: E402
    load_pins,
    migrate_pin_records,
    _pin_failures_from_payloads,
    write_pins,
)
from simulator.battery.score import (  # noqa: E402
    SCORE_ENGINE_SET,
    _render_score_report_from_public_payloads,
    _render_score_report_from_payloads_legacy,
    _ResidualJsonlRows,
    derive_store_stamp,
    emit_store_stamp_mismatch_warning,
    engines_from_names,
    load_legacy_score_rows,
    load_residuals_stamp,
    load_score_context,
    _matches_species_filter,
    normalize_species_filters,
    _score_store_to_jsonl,
    SpeciesFilterError,
    status_diff_rows,
    update_decision_band_ratchet,
    _write_headline_summary_from_accumulator_json,
    _write_headline_summary_from_public_payloads_json,
    counts_as_constraint,
    measured_engine_rail_records,
)
from simulator.battery.score_report_data import _counts_on_replay  # noqa: E402
from simulator.battery.reality_panel import (  # noqa: E402
    _build_reality_panel_identity_inputs,
    _build_identity_resolver,
    _nasa9_fit_aggregate_rows,
    _write_reality_panel_report_for_ledger,
    _reality_panel_sidecar_path,
    decide_reality_panel,
    partition_panel_rows,
    public_observations,
    reality_panel_markdown_lines,
)
from simulator.engine_cache import (  # noqa: E402
    _configured_engine_cache_path,
    _engine_cache_path_scope,
)
from scripts.battery_cache_equivalence import _studio_host  # noqa: E402
from simulator.battery.score_report import (  # noqa: E402
    _score_shard_failure_report_lines,
    format_nasa9_fit_comparison_stratum,
)
from simulator.battery.score_report_data import (  # noqa: E402
    nasa9_fit_comparison_report_data,
)

def _scoring_filter_record(
    *,
    engines,
    rail,
    work_id,
    limit,
    species_formulas,
) -> dict[str, object]:
    return {
        "species": list(species_formulas),
        "rail": None if rail is None else rail.value,
        "work": work_id,
        "limit": limit,
        "engines": [engine.value for engine in engines],
    }


def _is_subset_run(filters: Mapping[str, object]) -> bool:
    return (
        bool(filters["species"])
        or filters["rail"] is not None
        or filters["work"] is not None
        or filters["limit"] is not None
        or set(filters["engines"])
        != {engine.value for engine in SCORE_ENGINE_SET}
    )


def _scoring_output_directory(
    root: Path, filters: Mapping[str, object], *, subset: bool
) -> Path:
    battery = root / "data" / "battery"
    if not subset:
        return battery
    fingerprint = hashlib.sha256(
        json.dumps(filters, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:12]
    return battery / "subsets" / fingerprint


def _label_subset_report(
    report: str,
    *,
    filters: Mapping[str, object],
    subset: bool,
) -> str:
    if subset:
        heading, _separator, body = report.partition("\n")
        label = (
            "**SUBSET AGGREGATES:** This report covers only the selected references. "
            f"Filters: `{json.dumps(filters, sort_keys=True, separators=(',', ':'))}`"
        )
        report = f"{heading}\n\n{label}\n\n{body.lstrip()}"
    return report


def _observation_store_hash(root: Path) -> str:
    digest = hashlib.sha256()
    store = root / "data" / "literature" / "observations-v2"
    for path in sorted(iter_observation_store_paths(store)):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _openimcc_install_identity() -> dict[str, object]:
    spec = importlib.util.find_spec("openimcc")
    direct_url: dict[str, object] = {}
    try:
        direct_url = json.loads(
            importlib.metadata.distribution("openimcc").read_text("direct_url.json") or "{}"
        )
    except importlib.metadata.PackageNotFoundError:
        pass
    vcs = direct_url.get("vcs_info") if isinstance(direct_url, Mapping) else None
    return {
        "module_file": None if spec is None else spec.origin,
        "version": importlib.metadata.version("openimcc")
        if spec is not None
        else None,
        "installed_commit": vcs.get("commit_id")
        if isinstance(vcs, Mapping) else None,
    }


def _replace_history_revision(path: Path, record: Mapping[str, object]) -> None:
    revision = record["store_revision"]
    previous = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            old = json.loads(line)
            if (
                old.get("store_revision"), old.get("observation_store_sha256")
            ) != (revision, record.get("observation_store_sha256")):
                previous.append(old)
    previous.append(dict(record))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(item, sort_keys=True, separators=(",", ":")) + "\n" for item in previous),
        encoding="utf-8",
    )


def _measured_report(payload: Mapping[str, object]) -> str:
    lines = [
        "# Measured-tier battery accuracy headline",
        "",
        f"Store revision: `{payload['store_revision']}`",
        f"Observation-store SHA-256: `{payload['observation_store_sha256']}`",
        f"Elapsed: {payload['wall_seconds']} s wall, {payload['process_cpu_seconds']} s process CPU",
        f"Load average: `{payload['load_average']}`",
        "",
        "## Engine identities",
        "",
        "| engine | identity used |",
        "|---|---|",
        *[
            f"| {engine} | `{json.dumps(identity, sort_keys=True)}` |"
            for engine, identity in sorted(payload["engine_identities"].items())
        ],
        "",
        "Flagged numeric predictions are retained in their own metric bucket. Refusals are counts by typed reason and have no error value.",
        "",
        "| rail | native unit / metric | engine | population / source relation | candidates | numeric | certified | flagged | refused | in band | certified RMS | certified median | flagged RMS | flagged median | refusal reasons |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for row in payload["records"]:
        assert isinstance(row, Mapping)
        metrics = row.get("metrics") or []
        if not metrics:
            metrics = [{"unit": "—", "operation": "—", "rms": None, "median_abs": None}]
        for metric in metrics:
            assert isinstance(metric, Mapping)
            refusal = ", ".join(
                f"{reason}={count}" for reason, count in (row.get("refused_by_reason") or {}).items()
            ) or "—"
            lines.append(
                f"| {row['rail']} | {metric['unit']} / {metric['operation']} | {row['engine']} | {row.get('population', row['source_relation'])} | "
                f"{row['candidates']} | {row['numeric']} | {row['certified_numeric']} | "
                f"{row['flagged_numeric']} | {row['refused']} | {row['in_band']} | "
                f"{(metric.get('certified') or {}).get('rms') or '—'} | "
                f"{(metric.get('certified') or {}).get('median_abs') or '—'} | "
                f"{(metric.get('flagged') or {}).get('rms') or '—'} | "
                f"{(metric.get('flagged') or {}).get('median_abs') or '—'} | {refusal} |"
            )
    lines.append("")
    failures = payload.get("score_shard_failures") or ()
    if failures:
        lines.extend(_score_shard_failure_report_lines(failures))
        lines.append("")
    lines.extend(reality_panel_markdown_lines(payload.get("reality_panels")))
    return "\n".join(lines)


def _run_measured_headline(
    root: Path,
    engines: tuple,
    context=None,
    *,
    workers: int = 1,
    engine_cache_path: Path | None = None,
) -> int:
    started_wall = time.perf_counter()
    started_cpu = time.process_time()
    print("loading measured-tier score context", flush=True)
    context = context or load_score_context(root)
    with tempfile.TemporaryDirectory(
        prefix="battery-measured-comparisons-"
    ) as directory:
        comparison_path = Path(directory) / "compilation-comparisons.jsonl"
        _write_compilation_comparisons_jsonl(
            context,
            comparison_path,
            engines=engines,
            invoke_pure_phase=True,
        )
        comparison_rows = _load_compilation_comparison_rows(comparison_path)
        identity_inputs = _build_reality_panel_identity_inputs(
            context.observations,
            catalog=context.observations,
            comparison_rows=comparison_rows,
            identity_index=context._reality_panel_identity_index,
        )
    battery = root / "data" / "battery"
    residuals_path = battery / "residuals.jsonl"
    residuals_partial = residuals_path.with_name(residuals_path.name + ".partial")
    engine_identities: dict[str, object] = {
        engine.value: {"engine": engine.value} for engine in engines
    }
    handles: dict[str, object] = {}
    openimcc_handle = None
    close_engine_handle = None
    try:
        if any(engine.value == "openimcc" for engine in engines):
            from simulator.diagnostic_helpers.binary_pot_battery import (
                close_battery_engine_handle,
                open_battery_engine,
            )

            close_engine_handle = close_battery_engine_handle
            openimcc_install = _openimcc_install_identity()
            print(
                "openimcc install: "
                f"module={openimcc_install['module_file']} "
                f"version={openimcc_install['version']} "
                f"commit={openimcc_install['installed_commit']}",
                flush=True,
            )
            openimcc_handle = open_battery_engine("openimcc")
            handles["openimcc"] = openimcc_handle
            engine_identities["openimcc"] = dict(
                getattr(openimcc_handle, "identity", {}) or {}
            )
            engine_identities["openimcc"]["installation"] = openimcc_install
        score_handles = handles
        if workers > 1:
            if openimcc_handle is not None:
                assert close_engine_handle is not None
                close_engine_handle(openimcc_handle)
                openimcc_handle = None
            score_handles = {}
        with _engine_cache_path_scope(engine_cache_path):
            written, metadata = _score_store_to_jsonl(
                context,
                residuals_path,
                catalog=context.observations,
                engines=engines,
                root=root,
                include_diagnostics=False,
                measured_only=True,
                handles=score_handles,
                workers=workers,
                identity_inputs=identity_inputs,
            )
        reality_panel = (
            None
            if metadata.aggregate is None
            else getattr(metadata.aggregate, "reality_panel", None)
        )
        panel_path = _reality_panel_sidecar_path(battery)
        staged_panel_path = panel_path.with_name(panel_path.name + ".next")
        try:
            if reality_panel is not None:
                _write_reality_panel_report_for_ledger(
                    staged_panel_path,
                    reality_panel,
                    ledger_path=residuals_partial,
                )
            panel_path.unlink(missing_ok=True)
            os.replace(residuals_partial, residuals_path)
            if reality_panel is not None:
                os.replace(staged_panel_path, panel_path)
        finally:
            staged_panel_path.unlink(missing_ok=True)
            staged_panel_path.with_name(
                staged_panel_path.name + ".partial"
            ).unlink(missing_ok=True)
        residuals = _ResidualJsonlRows(
            residuals_path,
            metadata=metadata,
        )
        independent = (
            metadata.aggregate.count if metadata.aggregate is not None
            else sum(1 for row in residuals if counts_as_constraint(row))
        )
        records = measured_engine_rail_records(
            residuals, context=context, engines=engines
        )
        revision_result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
        try:
            load_average = list(os.getloadavg())
        except (AttributeError, OSError):
            load_average = None
        payload: dict[str, object] = {
            "kind": "measured_engine_accuracy_headline",
            "schema_version": "v1",
            "store_revision": revision_result.stdout.strip(),
            "observation_store_sha256": _observation_store_hash(root),
            "engine_identities": engine_identities,
            "wall_seconds": round(time.perf_counter() - started_wall, 3),
            "process_cpu_seconds": round(time.process_time() - started_cpu, 3),
            "load_average": load_average,
            "records": records,
            "engine_cache": _engine_cache_summary(
                engine_cache_path,
                local_counters=metadata.engine_cache_counters,
                local_runtime_identities=metadata.engine_cache_runtime_identities,
            ),
        }
        if reality_panel is not None:
            payload["reality_panels"] = reality_panel
        if metadata.shard_failures:
            payload["score_shard_failures"] = [
                dict(failure) for failure in metadata.shard_failures
            ]
        summary_path = battery / "score-summary.json"
        summary_partial = summary_path.with_name(summary_path.name + ".partial")
        report_path = battery / "score-report.md"
        report_partial = report_path.with_name(report_path.name + ".partial")
        summary_partial.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        report_partial.write_text(_measured_report(payload), encoding="utf-8")
        os.replace(summary_partial, summary_path)
        os.replace(report_partial, report_path)
        _replace_history_revision(battery / "score-history.jsonl", payload)
        print(
            f"measured headline residuals={written} independent={independent} wall={payload['wall_seconds']}s "
            f"cpu={payload['process_cpu_seconds']}s loadavg={load_average}",
            flush=True,
        )
        for row in records:
            if row["candidates"] or row["numeric"] or row["refused"]:
                print(
                    f"{row['engine']} {row['rail']}: candidates={row['candidates']} "
                    f"numeric={row['numeric']} certified={row['certified_numeric']} "
                    f"flagged={row['flagged_numeric']} refused={row['refused']}"
                )
        return 0
    finally:
        if openimcc_handle is not None and close_engine_handle is not None:
            close_engine_handle(openimcc_handle)


def _progress_wait(proc: subprocess.Popen[str], *, label: str) -> int:
    start = time.monotonic()
    while True:
        try:
            return proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            elapsed = int(time.monotonic() - start)
            print(f"studio wait {elapsed}s {label}", flush=True)


def _run_studio(
    engines: list[str],
    extra: list[str],
    *,
    engine_cache_path: Path | None = None,
    studio_host: str,
    output_directory: Path,
    remote_output_directory: Path,
) -> tuple[str | None, Path | None, dict[str, object] | None]:
    """Dispatch MELTS engines to the configured Studio host."""

    remote_root = "/tmp/battery-score-impl-chunk2"
    print(f"rsync worktree → {studio_host}:{remote_root}", flush=True)
    rsync_args = [
        "rsync",
        "-a",
        "--delete",
        "--exclude",
        ".venv",
        "--exclude",
        ".git",
        "--exclude",
        "__pycache__",
    ]
    remote_cache_path = None
    if engine_cache_path is not None:
        resolved_cache_path = engine_cache_path.resolve()
        try:
            relative_cache_path = resolved_cache_path.relative_to(ROOT)
        except ValueError:
            remote_cache_path = str(engine_cache_path)
        else:
            remote_cache_path = relative_cache_path.as_posix()
            rsync_args.extend(["--exclude", f"/{remote_cache_path}"])
    rsync_args.extend([f"{ROOT}/", f"{studio_host}:{remote_root}/"])
    rsync = subprocess.run(rsync_args, check=False)
    if rsync.returncode != 0:
        print(f"studio rsync failed: {rsync.returncode}", flush=True)
        return None, None, None
    remote_py = "~/repos/regolith-pyrolysis-simulator/.venv/bin/python"
    engine_csv = ",".join(engines)
    remote_extra = list(extra)
    if remote_cache_path is not None:
        remote_extra.extend(
            ["--engine-cache", shlex.quote(remote_cache_path)]
        )
    extra_args = " ".join(remote_extra)
    remote = (
        f"hostname; "
        f"cd {remote_root} && "
        f"{remote_py} scripts/battery_score.py "
        f"--engines {engine_csv} {extra_args}"
    )
    print(f"ssh {studio_host} (detached MELTS arm)", flush=True)
    proc = subprocess.Popen(
        ["ssh", "-o", "BatchMode=yes", studio_host, remote],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    hostname = None
    start = time.monotonic()
    assert proc.stdout is not None
    while True:
        line = proc.stdout.readline()
        if line:
            text = line.rstrip()
            print(f"studio: {text}", flush=True)
            if hostname is None and text and " " not in text:
                hostname = text
            continue
        if proc.poll() is not None:
            break
        elapsed = int(time.monotonic() - start)
        print(f"studio wait {elapsed}s ssh {studio_host}", flush=True)
        time.sleep(60)
    code = proc.wait()
    if code != 0:
        print(f"studio score failed: {code}", flush=True)
        return hostname, None, None
    remote_output = (Path(remote_root) / remote_output_directory).as_posix()
    output_directory.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "rsync",
            "-a",
            f"{studio_host}:{remote_output}/residuals.jsonl",
            str(output_directory / "residuals.jsonl"),
        ],
        check=False,
    )
    subprocess.run(
        [
            "rsync",
            "-a",
            f"{studio_host}:{remote_output}/score-report.md",
            str(output_directory / "score-report.md"),
        ],
        check=False,
    )
    with tempfile.NamedTemporaryFile(
        prefix="regolith-studio-compilation-comparisons-",
        suffix=".jsonl",
        delete=False,
    ) as stream:
        studio_comparisons_path = Path(stream.name)
    copied = subprocess.run(
        [
            "rsync",
            "-a",
            f"{studio_host}:{remote_output}/compilation-comparisons.jsonl",
            str(studio_comparisons_path),
        ],
        check=False,
    )
    if copied.returncode != 0 or studio_comparisons_path.stat().st_size == 0:
        studio_comparisons_path.unlink(missing_ok=True)
        studio_comparisons_path = None
    studio_cache_summary = None
    if remote_cache_path is not None:
        remote_summary_path = f"{remote_output}/score-summary.json"
        summary = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                studio_host,
                f"cat {shlex.quote(remote_summary_path)}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if summary.returncode == 0:
            try:
                remote_payload = json.loads(summary.stdout)
                candidate = remote_payload.get("engine_cache")
                if isinstance(candidate, dict):
                    studio_cache_summary = candidate
            except json.JSONDecodeError:
                pass
        if studio_cache_summary is None:
            print("studio cache counters were unavailable", flush=True)
    return hostname, studio_comparisons_path, studio_cache_summary


def _engine_cache_summary(
    cache_path: Path | None,
    studio_cache_summary: Mapping[str, object] | None = None,
    local_counters: Mapping[str, object] | None = None,
    local_runtime_identities: Mapping[str, str] | None = None,
) -> dict[str, object]:
    engines = tuple(engine.value for engine in SCORE_ENGINE_SET)
    by_engine: dict[str, dict[str, int]] = {
        engine: {name: 0 for name in ("hits", "misses", "stores")}
        for engine in engines
    }
    counters_by_engine: dict[str, dict[str, int]] = {}
    sources = [local_counters or {}]
    if studio_cache_summary is not None:
        # A studio summary written by this scorer carries counters_by_engine,
        # a superset of by_engine (hits/misses/stores plus not_stored:* and
        # uncacheable:*). Prefer it so studio-dispatched MELTS engines keep
        # their not-stored breakdown; fall back to by_engine for an older
        # studio summary that predates the field.
        studio_counts = studio_cache_summary.get("counters_by_engine")
        if not isinstance(studio_counts, Mapping):
            studio_counts = studio_cache_summary.get("by_engine", {})
        if isinstance(studio_counts, Mapping):
            sources.append(studio_counts)
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        for engine, counts in source.items():
            if not isinstance(counts, Mapping):
                continue
            target = by_engine.setdefault(str(engine), {"hits": 0, "misses": 0, "stores": 0})
            detail = counters_by_engine.setdefault(str(engine), {})
            diagnostics = []
            for name, value in sorted(counts.items()):
                if not isinstance(value, int):
                    continue
                # Every integer counter (not_stored:<reason>, uncacheable:<type>,
                # read/store errors) is kept per engine for the not-stored audit
                # (b-1272); by_engine stays the hits/misses/stores contract.
                detail[name] = detail.get(name, 0) + value
                if name in target:
                    target[name] += value
                elif value:
                    diagnostics.append(f"{name}={value}")
            if diagnostics:
                print(f"engine cache {engine}: {' '.join(diagnostics)}", file=sys.stderr)
    runtime_identities = dict(local_runtime_identities or {})
    if studio_cache_summary is not None:
        studio_identities = studio_cache_summary.get("runtime_identities", {})
        if isinstance(studio_identities, Mapping):
            runtime_identities.update(
                {str(engine): str(identity) for engine, identity in studio_identities.items()}
            )
    summary: dict[str, object] = {
        "enabled": cache_path is not None or studio_cache_summary is not None,
        "by_engine": by_engine,
        "counters_by_engine": counters_by_engine,
        "runtime_identities": runtime_identities,
    }
    if cache_path is not None:
        summary["path"] = str(cache_path)
    if studio_cache_summary is not None:
        summary["studio_path"] = studio_cache_summary.get("path")
    return summary


def _attach_engine_cache_summary(
    path: Path,
    cache_path: Path | None,
    studio_cache_summary: Mapping[str, object] | None = None,
    local_counters: Mapping[str, object] | None = None,
    local_runtime_identities: Mapping[str, str] | None = None,
) -> None:
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["engine_cache"] = _engine_cache_summary(
        cache_path,
        studio_cache_summary,
        local_counters,
        local_runtime_identities,
    )
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Filtered --work/--rail/--species/--limit/--engines runs write under "
            "data/battery/subsets/<filter-hash>/ and do not refresh the published "
            "headline files. Run an unfiltered score to refresh the published headline."
        ),
    )
    parser.add_argument(
        "--engines",
        default=",".join(e.value for e in SCORE_ENGINE_SET),
        help="comma-separated engine names (default: explicit full set)",
    )
    parser.add_argument("--rail", default=None, help="restrict to one rail id")
    parser.add_argument("--work", default=None, help="restrict to one work_id or source_id")
    parser.add_argument("--limit", type=int, default=None, help="max observations")
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="spawn this many scorer processes (default: 1)",
    )
    parser.add_argument(
        "--species",
        default=None,
        help="restrict to one or more stored species formulas (comma-separated)",
    )
    parser.add_argument(
        "--studio",
        action="store_true",
        help=(
            "dispatch MELTS engines (alphamelts/thermoengine/magemin) to "
            "the configured Studio host"
        ),
    )
    parser.add_argument(
        "--write-pins",
        action="store_true",
        help="regenerate data/battery/pins.yaml from legacy pin sources (not residuals)",
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument(
        "--engine-cache",
        type=Path,
        default=None,
        help="reuse exact engine outputs from this SQLite cache file",
    )
    parser.add_argument(
        "--measured-headline",
        action="store_true",
        help="score measured-evidence candidates only and write the per-engine headline",
    )
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="rebuild score-report.md from existing residuals.jsonl",
    )
    parser.add_argument(
        "--update-band-ratchet",
        action="store_true",
        help="accept current source-derived decision-band minima into the ratchet file",
    )
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("--workers must be at least 1")

    cache_path_value = (
        str(args.engine_cache.expanduser())
        if args.engine_cache is not None
        else _configured_engine_cache_path()
    )
    engine_cache_path = (
        None if not cache_path_value else Path(cache_path_value).expanduser()
    )
    studio_host = _studio_host()
    if args.studio and not studio_host:
        parser.error("--studio requires REGOLITH_STUDIO_HOST to be set")

    if args.species is not None and (
        args.update_band_ratchet or args.measured_headline or args.report_only
    ):
        parser.error("--species is only supported during normal scoring")

    if args.update_band_ratchet:
        context = load_score_context(args.root)
        groups = update_decision_band_ratchet(context)
        print(f"decision-band ratchet groups={groups}")
        return 0

    engines = engines_from_names([p for p in args.engines.split(",") if p.strip()])
    rail = None if args.rail is None else canonicalize_rail(args.rail)

    if args.measured_headline:
        return _run_measured_headline(
            args.root,
            engines,
            workers=args.workers,
            engine_cache_path=engine_cache_path,
        )

    if args.write_pins:
        payload = migrate_pin_records(args.root)
        write_pins(payload, args.root / "data" / "battery" / "pins.yaml")
        print(f"pins={len(payload['pin_band_records'])} key_map={len(payload['key_map'])}")

    residuals_path = args.root / "data" / "battery" / "residuals.jsonl"
    report_path = args.root / "data" / "battery" / "score-report.md"
    compilation_comparisons_path = (
        args.root / "data" / "battery" / "compilation-comparisons.jsonl"
    )
    if args.report_only:
        output_directory = args.root / "data" / "battery"
        residuals_path = output_directory / "residuals.jsonl"
        report_path = output_directory / "score-report.md"
        try:
            context = load_score_context(args.root)
        except FileNotFoundError as exc:
            raise ValueError("Restore the observation catalog and supply a refreshed ledger.") from exc
        # Check before panel partitioning, which withholds unresolved references.
        payloads = tuple(
            row for row in _ResidualJsonlRows(residuals_path)
            if _counts_on_replay(row, context.observations)
        )
        old_rows = tuple(
            row for row in load_legacy_score_rows(args.root)
            if _counts_on_replay(row, context.observations)
        )
        comparison_rows = _load_battery_compilation_comparisons(output_directory)
        resolver = _build_identity_resolver(
            context.observations,
            comparison_rows=comparison_rows,
            identity_index=context._reality_panel_identity_index,
        )
        public_inputs, _held_out_inputs = partition_panel_rows(
            (*payloads, *old_rows),
            resolver=resolver,
            catalog=context.observations,
        )
        public_ids = {id(row) for row in public_inputs}
        public_payloads = tuple(row for row in payloads if id(row) in public_ids)
        public_old_rows = tuple(row for row in old_rows if id(row) in public_ids)
        report_observations = public_observations(
            context.observations,
            resolver=resolver,
            catalog=context.observations,
        )
        panel_path = _reality_panel_sidecar_path(
            output_directory
        )
        reality_panel = decide_reality_panel(
            payloads,
            resolver=resolver,
            scope_rows=(*payloads, *old_rows),
            catalog=context.observations,
            sidecar_path=panel_path,
        )
        recorded = load_residuals_stamp(residuals_path)
        live = derive_store_stamp(args.root)
        mismatch = emit_store_stamp_mismatch_warning(recorded, live)
        failures: list[dict] = []
        unmapped: list[str] = []
        diffs: list[dict] = []
        pins_file = args.root / "data" / "battery" / "pins.yaml"
        key_map: dict[str, str] = {}
        if pins_file.is_file():
            loaded = load_pins(pins_file)
            key_map = loaded["key_map"]
            failures = _pin_failures_from_payloads(
                payloads,
                loaded["pin_band_records"],
                compilation_comparisons=comparison_rows,
                resolver=resolver,
                catalog=context.observations,
            )
        diffs, unmapped = status_diff_rows(
            old_rows=public_old_rows,
            new_rows=public_payloads,
            key_map=key_map,
        )
        report = _render_score_report_from_public_payloads(
            public_payloads,
            engines=engines,
            hostname=socket.gethostname(),
            pin_failures=failures,
            status_diff=diffs,
            unmapped_legacy_keys=unmapped,
            store_stamp=recorded,
            mismatch_warning=mismatch,
            observations=report_observations,
            origins=context.origins,
            reality_panel=reality_panel,
        )
        safe_comparisons = _nasa9_fit_aggregate_rows(comparison_rows, resolver)
        report = format_nasa9_fit_comparison_stratum(
            report,
            nasa9_fit_comparison_report_data(safe_comparisons),
        )
        summary_path = output_directory / "score-summary.json"
        summary_partial_path = summary_path.with_name(summary_path.name + ".partial")
        report_partial_path = report_path.with_name(report_path.name + ".partial")
        report_partial_path.write_text(report, encoding="utf-8")
        _write_headline_summary_from_public_payloads_json(
            public_payloads,
            summary_partial_path,
            engines=engines,
            observations=report_observations,
            origins=context.origins,
            store_stamp=recorded,
            reality_panel=reality_panel,
        )
        _attach_engine_cache_summary(summary_partial_path, engine_cache_path)
        os.replace(summary_partial_path, summary_path)
        os.replace(report_partial_path, report_path)
        print(
            f"report-only residuals={len(public_payloads)} "
            f"pin_failures={len(failures)}"
        )
        return 0

    run_started_wall = time.perf_counter()
    run_started_cpu = time.process_time()
    context = load_score_context(args.root)
    try:
        species_formulas = normalize_species_filters(
            context,
            None if args.species is None else args.species.split(","),
        )
    except SpeciesFilterError as exc:
        parser.error(str(exc))
    filters = _scoring_filter_record(
        engines=engines,
        rail=rail,
        work_id=args.work,
        limit=args.limit,
        species_formulas=species_formulas,
    )
    subset = _is_subset_run(filters)
    output_directory = _scoring_output_directory(
        args.root, filters, subset=subset
    )
    residuals_path = output_directory / "residuals.jsonl"
    report_path = output_directory / "score-report.md"
    compilation_comparisons_path = output_directory / "compilation-comparisons.jsonl"

    melts = [e.value for e in engines if e.value in {"alphamelts", "thermoengine", "magemin"}]
    laptop = [e for e in engines if e.value not in {"alphamelts", "thermoengine", "magemin"}]
    studio_hostname = None
    studio_comparisons_path = None
    studio_cache_summary = None
    studio_routed = False
    host = socket.gethostname()
    if (
        args.studio
        and melts
        and studio_host not in host
        and "studio" not in host.lower()
    ):
        studio_routed = True
        extra = []
        if rail is not None:
            extra.extend(["--rail", rail.value])
        if args.work:
            extra.extend(["--work", args.work])
        if args.limit is not None:
            extra.extend(["--limit", str(args.limit)])
        if args.workers > 1:
            extra.extend(["--workers", str(args.workers)])
        if species_formulas:
            extra.extend(["--species", ",".join(species_formulas)])
        remote_filters = _scoring_filter_record(
            engines=engines_from_names(melts),
            rail=rail,
            work_id=args.work,
            limit=args.limit,
            species_formulas=species_formulas,
        )
        remote_output_directory = _scoring_output_directory(
            ROOT, remote_filters, subset=_is_subset_run(remote_filters)
        ).relative_to(ROOT)
        (
            studio_hostname,
            studio_comparisons_path,
            studio_cache_summary,
        ) = _run_studio(
            melts,
            extra,
            engine_cache_path=engine_cache_path,
            studio_host=studio_host,
            output_directory=output_directory,
            remote_output_directory=remote_output_directory,
        )
        engines = tuple(laptop)

    compilation_filter = None
    if species_formulas:
        selected_species = set(species_formulas)
        compilation_filter = lambda observation: _matches_species_filter(
            observation, selected_species
        )
    with tempfile.TemporaryDirectory(prefix="battery-pin-evidence-") as evidence_dir:
        full_comparisons_path = Path(evidence_dir) / "compilation-comparisons.jsonl"
        _write_compilation_comparisons_jsonl(
            context,
            full_comparisons_path,
            engines=engines,
            invoke_pure_phase=not studio_routed,
            work_id=args.work,
            rail=rail,
            **(
                {"observation_filter": compilation_filter}
                if compilation_filter is not None
                else {}
            ),
        )
        full_comparison_rows = _load_compilation_comparison_rows(
            full_comparisons_path
        )
        if studio_comparisons_path is not None:
            try:
                full_comparison_rows += tuple(
                    row
                    for row in _load_compilation_comparison_rows(studio_comparisons_path)
                    if is_nasa9_fit_row(row)
                )
            finally:
                studio_comparisons_path.unlink(missing_ok=True)

    identity_inputs = _build_reality_panel_identity_inputs(
        context.observations,
        catalog=context.observations,
        comparison_rows=full_comparison_rows,
        identity_index=context._reality_panel_identity_index,
    )

    with _engine_cache_path_scope(engine_cache_path):
        written, metadata = _score_store_to_jsonl(
            context,
            residuals_path,
            root=args.root,
            catalog=context.observations,
            engines=engines,
            rail=rail,
            species_formulas=species_formulas,
            work_id=args.work,
            limit=args.limit,
            workers=args.workers,
            identity_inputs=identity_inputs,
            _build_reality_panel=not studio_routed,
        )
    partial_path = residuals_path.with_name(residuals_path.name + ".partial")
    report_aggregate = metadata.aggregate
    assert report_aggregate is not None
    panel_path = _reality_panel_sidecar_path(output_directory)
    panel_stage_path = panel_path.with_name(panel_path.name + ".staged")
    payloads = _ResidualJsonlRows(
        partial_path,
        metadata=metadata,
    )
    recorded = load_residuals_stamp(partial_path)
    live = derive_store_stamp(args.root)
    mismatch = emit_store_stamp_mismatch_warning(recorded, live)

    summary_path = output_directory / "score-summary.json"
    summary_partial_path = summary_path.with_name(summary_path.name + ".partial")
    report_partial_path = report_path.with_name(report_path.name + ".partial")
    compilation_comparisons_partial_path = compilation_comparisons_path.with_name(
        compilation_comparisons_path.name + ".partial"
    )
    failures: list[dict] = []
    unmapped: list[str] = []
    diffs: list[dict] = []
    pins_file = args.root / "data" / "battery" / "pins.yaml"
    key_map: dict[str, str] = {}
    scored = report_aggregate.scored_count
    try:
        _write_reality_panel_report_for_ledger(
            panel_stage_path,
            report_aggregate.reality_panel,
            ledger_path=partial_path,
        )
        resolver = identity_inputs.resolver
        full_residual_rows = (
            *tuple(payloads),
            *getattr(metadata, "held_out_panel_rows", ()),
        )
        if pins_file.is_file():
            loaded = load_pins(pins_file)
            key_map = loaded["key_map"]
            failures = _pin_failures_from_payloads(
                full_residual_rows,
                loaded["pin_band_records"],
                compilation_comparisons=full_comparison_rows,
                resolver=resolver,
                catalog=context.observations,
            )
        safe_comparisons = _nasa9_fit_aggregate_rows(full_comparison_rows, resolver)
        compilation_comparisons_partial_path.write_text(
            "".join(
                json.dumps(
                    row,
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
                for row in safe_comparisons
            ),
            encoding="utf-8",
        )
        old_rows, _held_out_legacy_rows = partition_panel_rows(
            load_legacy_score_rows(args.root),
            resolver=resolver,
            catalog=context.observations,
        )
        diffs, unmapped = status_diff_rows(
            old_rows=old_rows,
            new_rows=payloads,
            key_map=key_map,
        )
        report = _render_score_report_from_payloads_legacy(
            payloads,
            context=context,
            engines=engines if not args.studio else engines_from_names(args.engines.split(",")),
            pin_failures=failures,
            status_diff=diffs,
            unmapped_legacy_keys=unmapped,
            studio_hostname=studio_hostname,
            store_stamp=recorded,
            _aggregate=report_aggregate,
            shard_failures=metadata.shard_failures,
            _rows_are_public=True,
            resolver=resolver,
            catalog=context.observations,
        )
        report = format_nasa9_fit_comparison_stratum(
            report,
            nasa9_fit_comparison_report_data(safe_comparisons),
        )
        summary_options = (
            {
                "filters": filters,
                "selected_references": metadata.selected_reference_count,
                "subset": True,
            }
            if subset
            else {}
        )
        _write_headline_summary_from_accumulator_json(
            report_aggregate,
            summary_partial_path,
            store_stamp=recorded,
            shard_failures=metadata.shard_failures,
            **summary_options,
        )
        _attach_engine_cache_summary(
            summary_partial_path,
            engine_cache_path,
            studio_cache_summary,
            metadata.engine_cache_counters,
            metadata.engine_cache_runtime_identities,
        )
        report = _label_subset_report(
            report,
            filters=filters,
            subset=subset,
        )
        report_partial_path.write_text(report, encoding="utf-8")
        os.replace(summary_partial_path, summary_path)
        os.replace(report_partial_path, report_path)
        os.replace(compilation_comparisons_partial_path, compilation_comparisons_path)
        panel_path.unlink(missing_ok=True)
        os.replace(partial_path, residuals_path)
        if panel_stage_path.is_file():
            os.replace(panel_stage_path, panel_path)
    finally:
        for staged_path in (
            compilation_comparisons_partial_path,
            partial_path,
            summary_partial_path,
            report_partial_path,
            panel_stage_path,
            panel_stage_path.with_name(panel_stage_path.name + ".partial"),
        ):
            staged_path.unlink(missing_ok=True)
    if subset:
        print(
            f"residuals={written} independent={report_aggregate.count} scored={scored} "
            f"references={metadata.selected_reference_count} "
            f"wall_seconds={time.perf_counter() - run_started_wall:.3f} "
            f"process_cpu_seconds={time.process_time() - run_started_cpu:.3f} "
            f"subset=true output={output_directory} "
            f"pin_failures={len(failures)} host={context.hostname}"
        )
    else:
        print(
            f"residuals={written} independent={report_aggregate.count} scored={scored} "
            f"pin_failures={len(failures)} host={context.hostname}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
