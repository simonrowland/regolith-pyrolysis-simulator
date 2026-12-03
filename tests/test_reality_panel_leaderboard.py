from __future__ import annotations

import json
import tarfile
from pathlib import Path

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
