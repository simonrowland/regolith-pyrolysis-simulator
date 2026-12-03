from __future__ import annotations

import json

from simulator.battery.leaderboard import (
    _leaderboard_with_panel_report,
    _markdown,
    leaderboard,
)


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
    assert "`identity_unknown`: 1" in panel_section
    assert "0.25" not in panel_section

    grouped = leaderboard(rows, feedstock="all", level="group", limit=10)
    assert grouped["total"] == 1
    assert "synthetic-held-out-row" not in json.dumps(grouped)
