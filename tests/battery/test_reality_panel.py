from __future__ import annotations

from simulator.battery.enums import Engine
from simulator.battery.reality_panel import REALITY_PANEL_ID, load_reality_panel
from simulator.battery.score import (
    ScoreContext,
    _render_score_report_from_payloads_legacy,
    render_score_report_from_payloads,
)


def _payload(
    source_id: str,
    observation_id: str,
    *,
    status: str = "match",
    value: str = "0.25",
    score_eligible: bool = True,
    proxy: bool = False,
) -> dict[str, object]:
    row: dict[str, object] = {
        "reference": observation_id,
        "source_id": source_id,
        "rail": "vapour",
        "status": status,
        "score_eligible": score_eligible,
        "exclusions": [],
        "candidate_request": {"engine": Engine.INTERNAL_ANALYTICAL.value},
        "candidate_observation": {
            "source_id": source_id,
            "observation_id": observation_id,
            "identity": {
                "species": {"formula": "SiO"},
                "quantity": "p_partial",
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
            "decision_band": {"unit": "dimensionless", "value": "0.3"},
        }
    if proxy:
        row["notices"] = [
            {
                "kind": "composition_from_sample_catalog",
                "reason": "composition_from_other_laboratory: synthetic test",
            }
        ]
    return row


def test_manifest_contains_only_landed_sources_with_exposure_basis() -> None:
    sources = load_reality_panel()

    assert REALITY_PANEL_ID == "reality-panel-v1"
    assert {source.source_id for source in sources} == {
        "kems-023-demaria-1973",
        "tyurnina-2023-sro-al2o3-sio2-vaporization",
    }
    assert {source.exposure_class for source in sources} == {"independent"}
    assert all("ledger" in source.basis.casefold() for source in sources)


def test_score_report_shows_panel_aggregates_and_refusal_counts_only() -> None:
    demaria = "kems-023-demaria-1973"
    tyurnina = "tyurnina-2023-sro-al2o3-sio2-vaporization"
    rows = (
        _payload(demaria, f"{demaria}::synthetic-held-out-row"),
        _payload(
            tyurnina,
            f"{tyurnina}::synthetic-refused-row",
            status="refused",
        ),
        _payload(
            demaria,
            f"{demaria}::synthetic-proxy-row",
            value="9.75",
            score_eligible=False,
            proxy=True,
        ),
    )

    report = render_score_report_from_payloads(
        rows,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        hostname="test",
    )
    panel_section = report.split("## Reality panel: reality-panel-v1", 1)[1].split(
        "## Flagged strata", 1
    )[0]

    assert "### independent" in panel_section
    assert "numeric-but-proxy-stratum: 1" in panel_section
    assert "`identity_unknown:fO2_Pa`: 1" in panel_section
    assert "synthetic-held-out-row" not in panel_section
    assert "synthetic-refused-row" not in panel_section
    assert "synthetic-proxy-row" not in panel_section
    assert "9.75" not in panel_section
    assert "0.25" not in panel_section

    legacy = _render_score_report_from_payloads_legacy(
        rows,
        context=ScoreContext({}, {}, {}, hostname="test"),
        engines=(Engine.INTERNAL_ANALYTICAL,),
        store_stamp={},
    )
    assert "## Reality panel: reality-panel-v1" in legacy
    assert "`identity_unknown:fO2_Pa`: 1" in legacy
