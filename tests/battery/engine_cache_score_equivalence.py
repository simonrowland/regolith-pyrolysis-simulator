from __future__ import annotations

import json
from pathlib import Path
from typing import Mapping

from simulator.battery.enums import Engine, Rail
from simulator.battery.score import _score_store_to_jsonl, load_score_context
from simulator.engine_cache import _engine_cache_path_scope
from tests.battery.test_engine_cache_equivalence import _canonical_residual_rows


ROOT = Path(__file__).resolve().parents[2]


def assert_residue_score_cache_equivalence(
    tmp_path: Path,
    *,
    source: str,
    test_experiment_ids: tuple[str, ...],
    required_reason: str | None,
    max_rows: int = 20,
    unsupported_species: frozenset[str] = frozenset(),
) -> None:
    import pytest

    pytest.importorskip("openimcc")
    context = load_score_context(sources=(source,))

    def score(
        label: str,
        cache_path: Path | None = None,
        *,
        workers: int = 1,
    ) -> tuple[bytes, Mapping[str, Mapping[str, object]]]:
        with _engine_cache_path_scope(cache_path):
            path = tmp_path / f"{label}.jsonl"
            _row_count, metadata = _score_store_to_jsonl(
                context,
                path,
                root=ROOT,
                engines=(Engine.OPENIMCC,),
                rail=Rail.RESIDUE_COMPOSITION,
                include_diagnostics=False,
                workers=workers,
                _test_experiment_ids=test_experiment_ids,
            )
        return (
            _canonical_residual_rows(path.with_name(path.name + ".partial")),
            metadata.engine_cache_counters or {},
        )

    off, _off_counts = score("off")
    off_parallel, _off_parallel_counts = score("off-parallel", workers=3)
    serial_cache = tmp_path / "openimcc-residue-serial.sqlite"
    parallel_cache = tmp_path / "openimcc-residue-parallel.sqlite"
    cold, cold_counts = score("cold", serial_cache)
    cold_parallel, cold_parallel_counts = score(
        "cold-parallel", parallel_cache, workers=3
    )
    warm, warm_counts = score("warm", serial_cache)
    parallel_warm, parallel_counts = score(
        "parallel-warm", parallel_cache, workers=3
    )

    assert off
    # Keeps the test small: a source with more printed cells per run states its own count.
    assert len(off.splitlines()) <= max_rows
    # A cohort of refusals would compare nothing. Species the scorer does not
    # model yet are named by the caller, so a change in which species are
    # refused across the cohort shows up here. Missing-channel rows carry the
    # notice asserted below.
    refused = {
        context.observations[json.loads(row)["reference"]].identity.species.formula
        for row in off.splitlines()
        if b'"outside_supported_species"' in row
    }
    assert refused == unsupported_species
    if required_reason is not None:
        assert f'"reason":"{required_reason}"'.encode() in off
    _assert_runs_match_off(
        off,
        {
            "off-parallel": off_parallel,
            "cold": cold,
            "cold-parallel": cold_parallel,
            "warm": warm,
            "parallel-warm": parallel_warm,
        },
    )
    for counts in (cold_counts, cold_parallel_counts):
        engine = counts[Engine.OPENIMCC.value]
        assert engine["misses"] > 0
        assert engine["stores"] > 0
    for counts in (warm_counts, parallel_counts):
        engine = counts[Engine.OPENIMCC.value]
        assert engine["hits"] > 0
        assert engine["misses"] == 0


def _assert_runs_match_off(off: bytes, runs: Mapping[str, bytes]) -> None:
    import difflib

    for run_name, rows in runs.items():
        if rows == off:
            continue
        diff = difflib.unified_diff(
            off.decode("utf-8").splitlines(),
            rows.decode("utf-8").splitlines(),
            fromfile="off",
            tofile=run_name,
            n=0,
            lineterm="",
        )
        first_hunk: list[str] = []
        found_hunk = False
        for line in diff:
            if line.startswith("@@"):
                if found_hunk:
                    break
                found_hunk = True
            if line.startswith(("--- ", "+++ ")) or found_hunk:
                first_hunk.append(line)
        raise AssertionError(
            f"{run_name} differs from off; first differing canonical rows:\n"
            + "\n".join(first_hunk)
        )
