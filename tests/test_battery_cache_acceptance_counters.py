from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from simulator.battery import score
from simulator.battery.score import SCORE_ENGINE_SET
from scripts import battery_cache_equivalence as gate
from scripts import battery_score


def _install_fake_slice(
    monkeypatch: Any,
    tmp_path: Path,
    *,
    mismatch: dict[str, bool],
) -> Path:
    spec_path = tmp_path / "slice.json"
    spec_path.write_text(
        json.dumps({"engines": [SCORE_ENGINE_SET[0].value], "workers": 2}),
        encoding="utf-8",
    )
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    # main() builds reality-panel identity inputs before the slice. These
    # tests replace the slice and must not load the observation catalog.
    monkeypatch.setattr(
        gate,
        "load_score_context",
        lambda _root: SimpleNamespace(
            observations={},
            _reality_panel_identity_index={},
        ),
    )
    monkeypatch.setattr(
        gate,
        "_build_reality_panel_identity_inputs",
        lambda *_args, **_kwargs: SimpleNamespace(),
    )

    def run_slice(_context: object, output_path: Path, **_kwargs: Any):
        run_name = output_path.stem
        if run_name.startswith("cold"):
            counts = {
                SCORE_ENGINE_SET[0].value: {
                    "hits": 0,
                    "misses": 1,
                    "stores": 1,
                    "store_error": 0,
                    "read_error": 0,
                    "conflicts": 0,
                }
            }
        elif run_name in {"warm", "parallel-warm"}:
            counts = {
                SCORE_ENGINE_SET[0].value: {
                    "hits": 1,
                    "misses": 0,
                    "stores": 0,
                    "store_error": 0,
                    "read_error": 0,
                    "conflicts": 0,
                }
            }
        else:
            counts = {}
        rows = (
            ["different-row"]
            if mismatch["enabled"] and run_name == "cold"
            else ["same-row"]
        )
        return rows, counts

    monkeypatch.setattr(gate, "_run_slice", run_slice)
    return spec_path


def test_counter_table_is_printed_on_success_and_failure(
    tmp_path: Path,
    monkeypatch: Any,
    capsys: Any,
) -> None:
    mismatch = {"enabled": False}
    spec_path = _install_fake_slice(monkeypatch, tmp_path, mismatch=mismatch)

    assert gate.main([str(spec_path)]) == 0
    success = capsys.readouterr()
    success_lines = [
        line
        for line in success.out.splitlines()
        if line.startswith("engine_cache_counters run=")
    ]
    assert len(success_lines) == 6
    engine_id = SCORE_ENGINE_SET[0].value
    assert any(
        "engine_cache_counters run=parallel-warm" in line
        and f"{engine_id}:hits=1,misses=0,stores=0" in line
        and "store_error=0" in line
        for line in success_lines
    )

    mismatch["enabled"] = True
    assert gate.main([str(spec_path)]) == 1
    failure = capsys.readouterr()
    failure_lines = [
        line
        for line in failure.out.splitlines()
        if line.startswith("engine_cache_counters run=")
    ]
    assert len(failure_lines) == 6
    assert "canonical residual rows differ from the off run" in failure.err


def test_store_error_fails_whole_store_cache_gate(
    tmp_path: Path,
    monkeypatch: Any,
    capsys: Any,
) -> None:
    spec_path = _install_fake_slice(
        monkeypatch, tmp_path, mismatch={"enabled": False}
    )
    run_slice = gate._run_slice

    def with_store_error(context: object, output_path: Path, **kwargs: Any):
        rows, counts = run_slice(context, output_path, **kwargs)
        if output_path.stem == "cold":
            engine_id = SCORE_ENGINE_SET[0].value
            counts[engine_id]["store_error"] = 1
        return rows, counts

    monkeypatch.setattr(gate, "_run_slice", with_store_error)

    assert gate.main([str(spec_path)]) == 1
    failure = capsys.readouterr()
    assert "store_error>0" in failure.err


def test_score_summary_preserves_dynamic_not_stored_counters() -> None:
    summary = battery_score._engine_cache_summary(
        None,
        local_counters={
            "vaporock": {
                "not_stored:cacheable_false": 3,
                "not_stored:refusal:engine_timeout": 4,
                "not_stored:readonly": 2,
                "uncacheable:list": 1,
            }
        },
    )

    # by_engine keeps the hits/misses/stores contract; the full per-reason
    # breakdown is in counters_by_engine.
    assert summary["by_engine"]["vaporock"] == {"hits": 0, "misses": 0, "stores": 0}
    assert summary["counters_by_engine"]["vaporock"] == {
        "not_stored:cacheable_false": 3,
        "not_stored:refusal:engine_timeout": 4,
        "not_stored:readonly": 2,
        "uncacheable:list": 1,
    }


def test_studio_summary_keeps_not_stored_breakdown() -> None:
    studio = {
        "by_engine": {"alphamelts": {"hits": 5, "misses": 7, "stores": 3}},
        "counters_by_engine": {
            "alphamelts": {
                "hits": 5,
                "misses": 7,
                "stores": 3,
                "not_stored:refusal:untyped": 4,
            }
        },
    }
    summary = battery_score._engine_cache_summary(None, studio_cache_summary=studio)

    assert summary["by_engine"]["alphamelts"] == {"hits": 5, "misses": 7, "stores": 3}
    assert summary["counters_by_engine"]["alphamelts"]["not_stored:refusal:untyped"] == 4
    counts = summary["counters_by_engine"]["alphamelts"]
    assert counts["misses"] == counts["stores"] + counts["not_stored:refusal:untyped"]


def test_older_studio_summary_without_counters_still_merges() -> None:
    studio = {"by_engine": {"alphamelts": {"hits": 2, "misses": 1, "stores": 1}}}
    summary = battery_score._engine_cache_summary(None, studio_cache_summary=studio)

    assert summary["by_engine"]["alphamelts"] == {"hits": 2, "misses": 1, "stores": 1}


def test_parallel_warm_worker_counters_are_summed_per_engine(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    class _Stream(score._ResidualJsonlStream):
        def __init__(self, path: Path, **_kwargs: Any) -> None:
            self.partial_path = path.with_name(path.name + ".partial")
            self.store_stamp = score.derive_store_stamp(score.REPO_ROOT)
            header = (score.dumps_store_stamp(self.store_stamp) + "\n").encode(
                "utf-8"
            )
            self.partial_path.write_bytes(header)
            self.count = 0
            self.band_values: dict = {}
            self.headline_band_values: dict = {}
            self.tier_band_values: dict = {}
            self.report_aggregate = None
            self.static_refusal_counts: dict = {}
            self.selected_reference_ids: set[str] = set()
            self._database = None
            # The parallel path asks the stream which refs stay public.
            # These stand-in rows are not held out.
            self.catalog = {}
            self.panel_rows = []
            self.panel_withheld_counts: dict[str, int] = {}
            self.panel_identity_resolver = SimpleNamespace(
                exposures={},
                source_class=lambda _row: "public",
            )

        def append_payload_line(self, *_args: Any, **_kwargs: Any) -> None:
            self.count += 1

        def finalize(self, **_kwargs: Any) -> None:
            return None

        def close(self) -> None:
            return None

    context = None
    refs = tuple(
        SimpleNamespace(observation_id=f"ref-{index}") for index in (1, 2)
    )
    prepared = SimpleNamespace(
        context=context,
        engine_set=SCORE_ENGINE_SET,
        refs=refs,
    )
    monkeypatch.setattr(score, "_ResidualJsonlStream", _Stream)
    monkeypatch.setattr(score, "_prepare_score_run", lambda *_args, **_kwargs: prepared)
    monkeypatch.setattr(
        score,
        "_partition_score_refs",
        lambda *_args, **_kwargs: ((refs[0],), (refs[1],)),
    )

    def _parallel_map(tasks, _worker, **kwargs):
        assert kwargs["max_workers"] == 2
        store_stamp = kwargs["initargs"][-1]
        header = (score.dumps_store_stamp(store_stamp) + "\n").encode("utf-8")
        results = []
        for index, engine, _refs, shard_path, _root in tasks:
            shard = Path(shard_path)
            shard.write_bytes(header)
            shard.with_name(shard.name + ".order").write_text("", encoding="utf-8")
            counters = (
                {}
                if engine.value == "internal-analytical"
                else {
                    engine.value: {
                        "hits": 1,
                        "misses": 0,
                        "stores": 0,
                        "store_error": 0,
                        "read_error": 0,
                        "conflicts": 0,
                    }
                }
            )
            results.append(
                score._ScoreShardResult(
                    partial_path=str(shard),
                    row_count=0,
                    counters=counters,
                    runtime_identities={},
                )
            )
        assert len(results) == 2 * len(SCORE_ENGINE_SET)
        return results

    monkeypatch.setattr(score, "supervised_process_map", _parallel_map)
    _rows, metadata = score._score_store_to_jsonl(
        context,
        tmp_path / "parallel-warm.jsonl",
        workers=2,
        identity_inputs=SimpleNamespace(),
    )

    assert metadata.selected_reference_ids == {"ref-1", "ref-2"}
    assert metadata.engine_cache_counters is not None
    assert set(metadata.engine_cache_counters) == {
        engine.value
        for engine in SCORE_ENGINE_SET
        if engine.value != "internal-analytical"
    }
    for engine in SCORE_ENGINE_SET:
        if engine.value == "internal-analytical":
            continue
        counters = metadata.engine_cache_counters[engine.value]
        assert counters["hits"] == 2
        assert counters["misses"] == 0
        assert counters["stores"] == 0
        assert counters["store_error"] == 0
        assert counters["read_error"] == 0
        assert counters["conflicts"] == 0
