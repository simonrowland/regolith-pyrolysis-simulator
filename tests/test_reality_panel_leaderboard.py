from __future__ import annotations

import json
import tarfile
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from scripts import battery_score as scorer_cli
import simulator.battery.score as score_module
from simulator.battery.enums import (
    Engine,
    ExecutionState,
    MetricOperation,
    Quantity,
    Rail,
    RefusalReason,
    ResidualStatus,
)
from simulator import engine_cache
from simulator.battery.leaderboard import (
    _leaderboard_with_panel_report,
    _markdown,
    _csv_text,
    _json_text,
    _reality_panel_csv_text,
    leaderboard,
    main,
)
from simulator.battery.reality_panel import reality_panel_report_payloads
from simulator.battery.records import DecisionBand, ResidualNumeric, ResidualRefusal
from simulator.battery.score import (
    ScoreContext,
    _render_score_report_from_payloads_legacy,
    _write_headline_summary_from_accumulator_json,
    render_score_report,
    render_score_report_from_payloads,
    write_headline_summary_json,
    write_residuals_jsonl,
)
from simulator.battery.score_run import _score_store_to_jsonl
from tests.battery import factories as F


def _row(
    source_id: str,
    observation_id: str,
    *,
    status: str = "match",
    value: str = "0.25",
) -> dict[str, object]:
    row: dict[str, object] = {
        "reference": observation_id,
        "source_id": source_id,
        "rail": "vapour",
        "status": status,
        "candidate_request": {"engine": "internal-analytical"},
        "candidate_observation": {
            "source_id": source_id,
            "observation_id": observation_id,
            "engine": {"name": "internal-analytical"},
            "identity": {
                "species": {"formula": "SiO"},
                "temperature_K": {"tag": "value", "value": "1800"},
            },
            "value": {"kind": "point", "point": "2"},
        },
    }
    if status == "refused":
        row["refusal"] = {"reason": "identity_unknown", "detail": {"reason": "fO2_Pa"}}
    else:
        row["numeric"] = {
            "operation": "dex",
            "unit": "dimensionless",
            "value": value,
        }
    return row


def _panel_free_json(text: str) -> str:
    payload = json.loads(text)
    payload.pop("reality_panels", None)
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, indent=2) + "\n"


def _panel_free_markdown(text: str) -> str:
    start = text.find("## Reality panel: reality-panel-v1")
    if start < 0:
        return text
    end = text.find("\n## Flagged strata", start)
    if end >= 0:
        return text[:start] + text[end + 1 :]
    return text[:start].rstrip() + "\n"


def _write_archive(path: Path, rows: list[dict[str, object]]) -> None:
    residuals = path.with_suffix(".jsonl")
    residuals.write_text(
        json.dumps({"kind": "battery_store_stamp", "revision": "fixture"})
        + "\n"
        + "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )
    with tarfile.open(path, "w:gz") as bundle:
        bundle.add(residuals, arcname="data/battery/residuals.jsonl")


def test_leaderboard_suppresses_independent_rows_and_reports_panel_aggregates() -> None:
    independent_source = "kems-023-demaria-1973"
    rows = [
        _row(independent_source, f"{independent_source}::synthetic-held-out-row"),
        _row(
            "tyurnina-2023-sro-al2o3-sio2-vaporization",
            "synthetic-refused-row",
            status="refused",
        ),
        _row("synthetic-source", "synthetic-unrelated-row", value="0.1"),
    ]

    result, panel = _leaderboard_with_panel_report(
        rows, feedstock="all", level="row", limit=10
    )
    public_result = leaderboard(rows, feedstock="all", level="row", limit=10)
    markdown = _markdown(result, reality_panel=panel)
    panel_section = markdown.split("## Reality panel: reality-panel-v1", 1)[1]

    assert set(public_result) == {
        "schema",
        "filters",
        "total",
        "limit",
        "offset",
        "rows",
        "reality_panels",
    }
    assert public_result["schema"] == "battery-leaderboard.v1"
    assert public_result["total"] == 1
    assert [row["observation_id"] for row in public_result["rows"]] == [
        "synthetic-unrelated-row"
    ]
    assert "synthetic-held-out-row" not in json.dumps(public_result)
    assert "synthetic-refused-row" not in json.dumps(public_result)
    assert "synthetic-held-out-row" not in markdown
    assert "synthetic-refused-row" not in markdown
    assert "### independent" in panel_section
    assert "candidate residuals: 2" in panel_section
    assert "`identity_unknown:fO2_Pa`: 1" in panel_section
    assert "0.25" not in panel_section

    grouped = leaderboard(rows, feedstock="all", level="group", limit=10)
    assert grouped["total"] == 1
    assert "synthetic-held-out-row" not in json.dumps(grouped)


def test_single_independent_proxy_is_absent_from_every_leaderboard_output() -> None:
    source = "kems-023-demaria-1973"
    proxy = _row(source, f"{source}::synthetic-independent-proxy", value="-0.54321")
    proxy["notices"] = [
        {
            "kind": "composition_from_sample_catalog",
            "reason": "composition_from_other_laboratory: synthetic test",
        }
    ]
    rows = [proxy]

    result, panel = _leaderboard_with_panel_report(
        rows, feedstock="all", level="row", limit=10
    )
    public_result = leaderboard(rows, feedstock="all", level="row", limit=10)
    markdown = _markdown(result, reality_panel=panel)
    ranked_csv = _csv_text(result)
    panel_csv = "" if panel is None else _reality_panel_csv_text(panel)

    for output in (
        json.dumps(public_result),
        _json_text(public_result),
        markdown,
        ranked_csv,
        panel_csv,
    ):
        assert "synthetic-independent-proxy" not in output
        assert "-0.54321" not in output
    assert public_result["rows"] == []
    assert public_result["total"] == 0
    assert "rms_dex" not in ranked_csv.splitlines()[1]
    assert "reality_panels" not in ranked_csv


def test_leaderboard_uses_candidate_request_for_held_out_source_attribution() -> None:
    source = "kems-023-demaria-1973"
    row = _row(source, f"{source}::synthetic-independent-proxy", value="-0.54321")
    row.pop("source_id")
    row.pop("candidate_observation")
    row.pop("reference")
    row["candidate_request"] = {
        "engine": "internal-analytical",
        "observation_id": f"{source}::synthetic-independent-proxy",
    }

    result = leaderboard([row], feedstock="all", level="row", limit=10)

    assert result["rows"] == []
    assert result["reality_panels"]["classes"]["independent"]["n_candidates"] == 1


def test_csv_cli_writes_panel_aggregates_to_a_separate_sibling(tmp_path: Path) -> None:
    source = "kems-023-demaria-1973"
    row = _row(source, f"{source}::synthetic-independent-proxy", value="-0.54321")
    residuals = tmp_path / "residuals.jsonl"
    residuals.write_text(
        json.dumps({"kind": "battery_store_stamp", "revision": "synthetic"})
        + "\n"
        + json.dumps(row)
        + "\n",
        encoding="utf-8",
    )
    archive = tmp_path / "battery.tgz"
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(residuals, arcname="data/battery/residuals.jsonl")
    csv_path = tmp_path / "leaderboard.csv"

    assert main(
        [
            "--archive",
            str(archive),
            "--feedstock",
            "all",
            "--format",
            "csv",
            "--out",
            str(csv_path),
        ]
    ) == 0

    panel_path = tmp_path / "leaderboard-reality-panels.csv"
    assert csv_path.is_file()
    assert panel_path.is_file()
    ranked_csv = csv_path.read_text(encoding="utf-8")
    assert ranked_csv.splitlines()[1].split(",") == [
        "rank",
        "observation_id",
        "source",
        "rail",
        "species",
        "engine",
        "T_K",
        "observed",
        "predicted",
        "residual",
        "unit",
        "flags",
    ]
    assert "-0.54321" not in ranked_csv
    panel_csv = panel_path.read_text(encoding="utf-8")
    assert "reality-panel-v1" in panel_csv
    assert "independent" in panel_csv
    assert "synthetic-independent-proxy" not in panel_csv
    assert "-0.54321" not in panel_csv


def test_two_independent_rows_suppress_singleton_unflagged_rms() -> None:
    source = "kems-023-demaria-1973"
    flagged = _row(source, f"{source}::synthetic-flagged", value="-0.9")
    flagged["notices"] = [
        {
            "kind": "composition_from_sample_catalog",
            "reason": "composition_from_other_laboratory: synthetic test",
        }
    ]
    unflagged = _row(source, f"{source}::synthetic-unflagged", value="0.2")
    result, panel = _leaderboard_with_panel_report(
        [flagged, unflagged], feedstock="all", level="group", limit=10
    )

    assert panel is not None
    aggregates = [
        row
        for row in panel["headline_rows"]
        if row["exposure_class"] == "independent"
    ]
    assert aggregates
    assert all(row["rms_dex"] is None for row in aggregates)
    assert all(row["suppressed"] == "n<3" for row in aggregates)
    assert "suppressed: n<3" in _markdown(result, reality_panel=panel)
    assert "n<3" in _reality_panel_csv_text(panel)


def test_two_independent_dex_rows_stay_suppressed_with_three_numeric_rows() -> None:
    source = "kems-023-demaria-1973"
    rows = [
        _row(source, f"{source}::synthetic-dex-1"),
        _row(source, f"{source}::synthetic-dex-2"),
        _row(source, f"{source}::synthetic-non-dex"),
    ]
    rows[-1]["numeric"]["operation"] = "ratio"

    _, panel = _leaderboard_with_panel_report(
        rows, feedstock="all", level="group", limit=10
    )

    assert panel is not None
    aggregates = [
        row
        for row in panel["headline_rows"]
        if row["exposure_class"] == "independent"
    ]
    assert aggregates
    assert all(row["rms_dex"] is None for row in aggregates)
    assert all(row["suppressed"] == "n<3" for row in aggregates)


def test_scorer_and_leaderboard_use_the_same_panel_numbers_and_refusal_keys() -> None:
    source = "kems-023-demaria-1973"
    rows = [
        _row(source, f"{source}::synthetic-1", value="0.2"),
        _row(source, f"{source}::synthetic-2", value="0.3"),
        _row(source, f"{source}::synthetic-3", value="0.4"),
        _row(
            source,
            f"{source}::synthetic-refusal",
            status="refused",
        ),
    ]
    scorer_panel = reality_panel_report_payloads(rows, observations=None, engines=())
    leaderboard_result = leaderboard(rows, feedstock="all", level="row", limit=10)

    assert scorer_panel is not None
    assert leaderboard_result["reality_panels"] == scorer_panel
    assert scorer_panel["classes"]["independent"]["refusal_counts"] == {
        "identity_unknown:fO2_Pa": 1
    }


def test_three_valid_independent_rows_report_shared_band_statistics() -> None:
    source = "kems-023-demaria-1973"
    rows = []
    for index, value in enumerate(("0.1", "0.2", "0.3"), start=1):
        row = _row(source, f"{source}::same-band-{index}", value=value)
        row["score_eligible"] = True
        row["numeric"]["decision_band"] = {
            "unit": "dimensionless",
            "value": "0.3",
        }
        rows.append(row)

    panel = reality_panel_report_payloads(rows, observations=None, engines=())

    assert panel is not None
    aggregate = next(
        row
        for row in panel["headline_rows"]
        if row["exposure_class"] == "independent"
    )
    assert aggregate["n"] == 3
    assert aggregate["n_banded"] == 3
    assert aggregate["band_width_dex"] == "0.3"
    assert aggregate["rms_over_band"] is not None
    assert aggregate["match_rate"] == 1.0


def test_reality_panel_sentinel_is_absent_from_every_report_path(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    source = "kems-023-demaria-1973"
    sentinel_key = f"{source}::SENTINELHELDOUT"
    live_sentinel = "987654.321"
    pin_sentinel = "PIN_SENTINEL_OUTSIDE_BAND"
    invalid_sentinels = ("INVALID_HELDOUT_A", "INVALID_HELDOUT_B")
    store_stamp = {
        "kind": "battery_store_stamp",
        "revision": "fixture",
        "rows_in": 2,
        "observations": 2,
        "works": 1,
        "experiments": 1,
        "queue": 0,
        "hard_issues": 0,
    }

    def payload_rows() -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        held_out = _row(source, sentinel_key, value="0.7134251")
        held_out["key"] = sentinel_key
        held_out["score_eligible"] = True
        held_out["pin_outcome"] = pin_sentinel
        held_out["candidate_observation"]["value"]["point"] = live_sentinel
        held_out["numeric"]["decision_band"] = {
            "unit": "dimensionless",
            "value": "0.3",
        }
        invalid_rows = []
        for index, value in enumerate(invalid_sentinels, start=1):
            row = _row(
                source,
                f"{source}::invalid-heldout-{index}",
                value=value,
            )
            row["key"] = f"{source}::invalid-heldout-{index}"
            row["score_eligible"] = True
            row["numeric"]["decision_band"] = {
                "unit": "dimensionless",
                "value": "0.3",
            }
            invalid_rows.append(row)
        public = [
            _row("public-source", "public-observation-a", value="0.1"),
            _row("public-source", "public-observation-b", value="0.2"),
        ]
        return [held_out, *invalid_rows, *public], public

    full_rows, public_rows = payload_rows()
    context = ScoreContext({}, {}, {})
    monkeypatch.setattr(score_module, "derive_store_stamp", lambda _root=None: store_stamp)
    monkeypatch.setattr(scorer_cli, "derive_store_stamp", lambda _root=None: store_stamp)
    monkeypatch.setattr(scorer_cli, "load_score_context", lambda _root: context)
    monkeypatch.setattr(scorer_cli, "load_residuals_stamp", lambda _path: store_stamp)
    monkeypatch.setattr(scorer_cli, "emit_store_stamp_mismatch_warning", lambda *_: None)
    monkeypatch.setattr(scorer_cli, "load_pins", lambda _path: {
        "key_map": {},
        "pin_band_records": [],
    })
    monkeypatch.setattr(scorer_cli, "_attach_engine_cache_summary", lambda *_: None)
    monkeypatch.setattr(scorer_cli, "format_nasa9_fit_comparison_stratum", lambda report, _data: report)
    monkeypatch.setattr(scorer_cli, "nasa9_fit_comparison_report_data", lambda rows: tuple(rows))

    def pin_failures(rows, *_args, **kwargs):
        failures = [
            {
                "key": row["key"],
                "live": row["candidate_observation"]["value"]["point"],
                "outcome": row["pin_outcome"],
            }
            for row in rows
            if row.get("pin_outcome")
        ]
        comparisons = tuple(kwargs.get("compilation_comparisons") or ())
        if any("SENTINELHELDOUT" in str(row.get("reference_id")) for row in comparisons):
            failures.append(
                {"key": sentinel_key, "live": "0.7134251", "outcome": pin_sentinel}
            )
        return failures

    def status_diffs(*, old_rows, new_rows, key_map):
        all_rows = (*tuple(old_rows), *tuple(new_rows))
        if any("SENTINELHELDOUT" in str(row.get("key") or "") for row in all_rows):
            return ([{"key": sentinel_key, "status": "STATUS_SENTINEL"}], [])
        return ([], [])

    monkeypatch.setattr(scorer_cli, "_pin_failures_from_payloads", pin_failures)
    monkeypatch.setattr(scorer_cli, "status_diff_rows", status_diffs)
    monkeypatch.setattr(
        scorer_cli,
        "load_legacy_score_rows",
        lambda root: ([{"key": sentinel_key}] if root.name == "report-full" else []),
    )

    report_outputs = []
    summary_outputs = []
    report_stdout = []
    for name, rows in (("report-full", full_rows), ("report-public", public_rows)):
        root = tmp_path / name
        battery = root / "data" / "battery"
        battery.mkdir(parents=True)
        (battery / "pins.yaml").write_text("fixture: true\n", encoding="utf-8")
        (battery / "residuals.jsonl").write_text(
            json.dumps(store_stamp) + "\n" + "".join(
                json.dumps(row, sort_keys=True) + "\n" for row in rows
            ),
            encoding="utf-8",
        )
        comparison_rows = (
            [{
                "reference_id": sentinel_key,
                "comparison_channel": "nasa9_fit:internal-analytical",
                "value": "0.7134251",
            }]
            if name == "report-full"
            else []
        )
        (battery / "compilation-comparisons.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in comparison_rows),
            encoding="utf-8",
        )
        assert scorer_cli.main(
            ["--root", str(root), "--report-only", "--engines", "internal-analytical"]
        ) == 0
        report_outputs.append((battery / "score-report.md").read_text(encoding="utf-8"))
        summary_outputs.append((battery / "score-summary.json").read_text(encoding="utf-8"))
        report_stdout.append(capsys.readouterr().out)

    assert _panel_free_markdown(report_outputs[0]) == report_outputs[1]
    assert _panel_free_json(summary_outputs[0]) == summary_outputs[1]
    assert report_stdout[0] == report_stdout[1]
    assert "suppressed: n<3" in report_outputs[0]
    assert any(
        row.get("suppressed") == "n<3"
        for row in json.loads(summary_outputs[0])["reality_panels"]["headline_rows"]
    )

    typed_holdout = replace(
        F.residual(
            key=sentinel_key,
            reference=f"{source}::typed-sentinel",
            status=ResidualStatus.MATCH,
            rail=Rail.VAPOUR,
            score_eligible=True,
            numeric=ResidualNumeric(
                MetricOperation.DEX,
                "dimensionless",
                Decimal("0.7134251"),
                DecisionBand(Decimal("0.3"), "dimensionless", "fixture", "row_printed"),
            ),
        ),
        candidate=live_sentinel,
    )
    typed_public = F.residual(
        key="public-source::typed-public",
        reference="public-source::typed-public",
        status=ResidualStatus.MATCH,
        rail=Rail.VAPOUR,
        score_eligible=True,
        numeric=ResidualNumeric(
            MetricOperation.DEX,
            "dimensionless",
            Decimal("0.1"),
            DecisionBand(Decimal("0.3"), "dimensionless", "fixture", "row_printed"),
        ),
    )
    typed_all = (typed_holdout, typed_public)
    pin_diagnostic = ({"key": sentinel_key, "outcome": pin_sentinel},)
    status_diagnostic = ({"old_key": sentinel_key, "new_status": "STATUS_SENTINEL"},)

    typed_summaries = []
    typed_ledgers = []
    for name, residuals in (("typed-full", typed_all), ("typed-public", (typed_public,))):
        summary_path = tmp_path / f"{name}-summary.json"
        ledger_path = tmp_path / f"{name}-residuals.jsonl"
        write_headline_summary_json(
            residuals,
            summary_path,
            context=context,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            root=tmp_path,
        )
        write_residuals_jsonl(residuals, {}, ledger_path, root=tmp_path)
        typed_summaries.append(summary_path.read_text(encoding="utf-8"))
        typed_ledgers.append(ledger_path.read_text(encoding="utf-8"))
    assert _panel_free_json(typed_summaries[0]) == typed_summaries[1]
    assert typed_ledgers[0] == typed_ledgers[1]
    assert any(
        row.get("suppressed") == "n<3"
        for row in json.loads(typed_summaries[0])["reality_panels"]["headline_rows"]
    )

    report_variants = (
        render_score_report_from_payloads(
            full_rows,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            hostname="sentinel-test",
            pin_failures=pin_diagnostic,
            status_diff=status_diagnostic,
            unmapped_legacy_keys=(sentinel_key,),
            observations=context.observations,
        ),
        _render_score_report_from_payloads_legacy(
            full_rows,
            context=context,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            pin_failures=pin_diagnostic,
            status_diff=status_diagnostic,
            unmapped_legacy_keys=(sentinel_key,),
            store_stamp=store_stamp,
        ),
        render_score_report(
            typed_all,
            context=context,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            pin_failures=pin_diagnostic,
            status_diff=status_diagnostic,
            unmapped_legacy_keys=(sentinel_key,),
            root=tmp_path,
        ),
    )
    public_report_variants = (
        render_score_report_from_payloads(
            public_rows,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            hostname="sentinel-test",
            observations=context.observations,
        ),
        _render_score_report_from_payloads_legacy(
            public_rows,
            context=context,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            store_stamp=store_stamp,
        ),
        render_score_report(
            (typed_public,),
            context=context,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            root=tmp_path,
        ),
    )
    for full_report, public_report in zip(report_variants, public_report_variants):
        assert _panel_free_markdown(full_report) == public_report

    stream_rows = full_rows
    compact_refusal = F.residual(
        key=f"{source}::SENTINELHELDOUT_COMPACT_REFUSAL",
        reference=f"{source}::SENTINELHELDOUT_COMPACT_REFUSAL",
        status=ResidualStatus.REFUSED,
        rail=Rail.VAPOUR,
        execution=ExecutionState.UNSUPPORTED,
        quantity=Quantity.P_SAT,
        refusal=ResidualRefusal(
            RefusalReason.UNSUPPORTED,
            {"reason": "quantity_not_predicted", "quantity": "p_sat"},
        ),
    )
    stream_refusal = compact_refusal

    def fake_score(context, *, _stream, engines, **_kwargs):
        for row in stream_rows:
            _stream.append_payload_line(json.dumps(row).encode("utf-8"))
        if stream_refusal is not None:
            _stream.append(stream_refusal, None)
        _stream.finalize(context=context, engines=engines)

    monkeypatch.setattr(score_module, "_score_store_with_decisions", fake_score)
    monkeypatch.setattr(engine_cache, "_engine_cache_path_scope_state", lambda: None)
    monkeypatch.setattr(engine_cache, "engine_cache_counters", lambda reset=False: {})
    monkeypatch.setattr(engine_cache, "engine_cache_runtime_identities", lambda: {})
    streamed_ledgers = []
    streamed_summaries = []
    streamed_aggregates = []
    for name, rows in (("stream-full", full_rows), ("stream-public", public_rows)):
        stream_rows = rows
        stream_refusal = compact_refusal if name == "stream-full" else None
        ledger_path = tmp_path / f"{name}.jsonl"
        count, metadata = _score_store_to_jsonl(
            context,
            ledger_path,
            root=tmp_path,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            workers=1,
            compact_static_refusals=True,
        )
        assert count == len(public_rows)
        summary_path = tmp_path / f"{name}-summary.json"
        _write_headline_summary_from_accumulator_json(
            metadata.aggregate, summary_path, store_stamp=store_stamp
        )
        streamed_ledgers.append(
            ledger_path.with_name(ledger_path.name + ".partial").read_text(
                encoding="utf-8"
            )
        )
        streamed_summaries.append(summary_path.read_text(encoding="utf-8"))
        streamed_aggregates.append(metadata.aggregate.reality_panel)
    assert streamed_ledgers[0] == streamed_ledgers[1]
    assert _panel_free_json(streamed_summaries[0]) == streamed_summaries[1]
    assert any(
        row.get("suppressed") == "n<3"
        for row in json.loads(streamed_summaries[0])["reality_panels"]["headline_rows"]
    )
    assert streamed_aggregates[0]["classes"]["independent"]["refusal_counts"] == {
        "unsupported:quantity_not_predicted": 1
    }

    full_archive = tmp_path / "full.tgz"
    public_archive = tmp_path / "public.tgz"
    _write_archive(full_archive, full_rows)
    _write_archive(public_archive, public_rows)
    full_result = leaderboard(full_rows, feedstock="all", level="row", limit=10)
    public_result = leaderboard(public_rows, feedstock="all", level="row", limit=10)
    assert full_result["reality_panels"] is not None
    assert any(
        row.get("suppressed") == "n<3"
        for row in full_result["reality_panels"]["headline_rows"]
        if row.get("exposure_class") == "independent"
    )
    assert _panel_free_json(_json_text(full_result)) == _json_text(public_result)
    full_markdown = _markdown(full_result, reality_panel=full_result["reality_panels"])
    public_markdown = _markdown(public_result)
    assert _panel_free_markdown(full_markdown) == public_markdown
    assert _csv_text(full_result) == _csv_text(public_result)

    leaderboard_outputs = [full_result, _json_text(full_result), full_markdown, _csv_text(full_result)]
    json_stdout = []
    csv_stdout = []
    markdown_stdout = []
    for archive, json_capture, csv_capture, md_capture in (
        (full_archive, json_stdout, csv_stdout, markdown_stdout),
        (public_archive, json_stdout, csv_stdout, markdown_stdout),
    ):
        assert main(["--archive", str(archive), "--feedstock", "all", "--format", "json"]) == 0
        json_capture.append(capsys.readouterr().out)
        assert main(["--archive", str(archive), "--feedstock", "all", "--format", "csv"]) == 0
        csv_capture.append(capsys.readouterr().out)
        assert main(["--archive", str(archive), "--feedstock", "all", "--format", "md"]) == 0
        md_capture.append(capsys.readouterr().out)
    assert _panel_free_json(json_stdout[0]) == json_stdout[1]
    assert csv_stdout[0] == csv_stdout[1]
    assert _panel_free_markdown(markdown_stdout[0]) == markdown_stdout[1]

    full_out = tmp_path / "full-leaderboard.csv"
    public_out = tmp_path / "public-leaderboard.csv"
    public_sidecar = public_out.with_name("public-leaderboard-reality-panels.csv")
    public_sidecar.write_text("stale SENTINELHELDOUT\n", encoding="utf-8")
    assert main([
        "--archive", str(full_archive), "--feedstock", "all", "--format", "csv",
        "--out", str(full_out),
    ]) == 0
    full_sidecar = full_out.with_name("full-leaderboard-reality-panels.csv")
    assert full_sidecar.is_file()
    assert main([
        "--archive", str(public_archive), "--feedstock", "all", "--format", "csv",
        "--out", str(public_out),
    ]) == 0
    assert not public_sidecar.exists()
    assert full_out.read_text(encoding="utf-8") == public_out.read_text(encoding="utf-8")

    outputs: list[object] = [
        *report_outputs,
        *summary_outputs,
        *report_stdout,
        *typed_summaries,
        *typed_ledgers,
        *report_variants,
        *public_report_variants,
        *streamed_ledgers,
        *streamed_summaries,
        *streamed_aggregates,
        *leaderboard_outputs,
        *json_stdout,
        *csv_stdout,
        *markdown_stdout,
        full_out.read_text(encoding="utf-8"),
        public_out.read_text(encoding="utf-8"),
        full_sidecar.read_text(encoding="utf-8"),
    ]
    sentinels = (
        "0.7134251",
        live_sentinel,
        "SENTINELHELDOUT",
        pin_sentinel,
        "STATUS_SENTINEL",
        *invalid_sentinels,
    )
    for output in outputs:
        rendered = output if isinstance(output, str) else json.dumps(output, default=str, sort_keys=True)
        for sentinel in sentinels:
            assert sentinel not in rendered
