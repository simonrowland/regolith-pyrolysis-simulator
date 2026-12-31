from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from simulator.battery.enums import (
    AmountBasis,
    Engine,
    ExecutionState,
    MetricOperation,
    NoticeKind,
    Quantity,
    Rail,
    ResidualStatus,
    SourceRelation,
)
from simulator.battery.records import (
    CandidateRequest,
    Composition,
    DecisionBand,
    Execution,
    Notice,
    Residual,
    ResidualNumeric,
)
from simulator.battery.reality_panel import (
    REALITY_PANEL_ID,
    load_reality_panel,
    reality_panel_report_payloads,
    write_reality_panel_report,
)
from simulator.battery.score import (
    ScoreContext,
    _render_score_report_from_payloads_legacy,
    render_score_report,
    render_score_report_from_payloads,
)
from tests.battery import factories as F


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


def test_score_report_shows_panel_aggregates_and_refusal_counts_only(
    tmp_path: Path,
) -> None:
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

    for row in rows:
        row.setdefault("notices", []).append({"kind": "fallback", "reason": "private detail"})
    battery = tmp_path / "data" / "battery"
    battery.mkdir(parents=True)
    (battery / "residuals.jsonl").write_text(
        '{"kind":"battery_store_stamp","residual_format":2}\n'
        + "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )
    panel = reality_panel_report_payloads(
        rows, observations={}, engines=(Engine.INTERNAL_ANALYTICAL,)
    )
    assert panel is not None
    write_reality_panel_report(battery / "reality-panels.json", panel)

    report = render_score_report_from_payloads(
        rows,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        hostname="test",
        observations={},
        output_directory=battery,
    )
    panel_section = report.split("## Reality panel: reality-panel-v1", 1)[1].split(
        "## Flagged strata", 1
    )[0]

    assert "### independent" in panel_section
    assert "suppressed: n<3" in panel_section
    assert "None" not in panel_section
    assert "numeric-but-proxy-stratum: 1" in panel_section
    assert "`identity_unknown:fO2_Pa`: 1" in panel_section
    assert "synthetic-held-out-row" not in panel_section
    assert "synthetic-refused-row" not in panel_section
    assert "synthetic-proxy-row" not in panel_section
    assert "9.75" not in panel_section
    assert "0.25" not in panel_section

    legacy = _render_score_report_from_payloads_legacy(
        rows,
        context=ScoreContext({}, {}, {}, hostname="test", root=tmp_path),
        engines=(Engine.INTERNAL_ANALYTICAL,),
        store_stamp={},
    )
    for rendered in (report, legacy):
        assert "Fallback notices missing from/to: 3" in rendered
        assert "- withheld: 3" in rendered
        assert "private detail" not in rendered
    assert "## Reality panel: reality-panel-v1" in legacy
    assert "suppressed: n<3" in legacy
    assert "`identity_unknown:fO2_Pa`: 1" in legacy


def test_score_report_never_repeats_an_independent_proxy_value() -> None:
    source = "kems-023-demaria-1973"
    rows = (
        _payload(
            source,
            f"{source}::synthetic-independent-proxy",
            value="-0.54321",
            score_eligible=False,
            proxy=True,
        ),
    )

    report = render_score_report_from_payloads(
        rows,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        hostname="test",
        observations={},
    )
    legacy = _render_score_report_from_payloads_legacy(
        rows,
        context=ScoreContext({}, {}, {}, hostname="test"),
        engines=(Engine.INTERNAL_ANALYTICAL,),
        store_stamp={},
    )

    for output in (report, legacy):
        assert "synthetic-independent-proxy" not in output
        assert "-0.54321" not in output


def test_typed_score_report_never_repeats_an_independent_proxy_value() -> None:
    source = "kems-023-demaria-1973"
    reference = f"{source}::synthetic-independent-proxy"
    composition = Composition(
        basis="sample_catalog_proxy",
        components=(("SiO2", Decimal("0.5")), ("Na2O", Decimal("0.5"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
        proxy_flag="composition_from_sample_catalog",
    )
    observation = F.observation(
        reference,
        "synthetic-exp",
        F.activity_identity(
            formula="SiO",
            component_basis="SiO",
            composition=composition,
        ),
        Decimal("1"),
        source_id=source,
    )
    residual = Residual(
        key=f"{reference}::internal-analytical",
        reference=reference,
        execution=Execution(ExecutionState.PRODUCED),
        rail=Rail.VAPOUR,
        status=ResidualStatus.NO_BAND,
        source_relation=SourceRelation.INDEPENDENT,
        score_eligible=False,
        exclusions=(),
        notices=(
            Notice(
                kind=NoticeKind.COMPOSITION_FROM_SAMPLE_CATALOG,
                affected_quantities=(Quantity.ACTIVITY,),
                reason="composition_from_other_laboratory: synthetic test",
                origin="synthetic-test",
            ),
        ),
        candidate_request=CandidateRequest(
            "synthetic-exp", Quantity.ACTIVITY, Engine.INTERNAL_ANALYTICAL, "analytic"
        ),
        numeric=ResidualNumeric(
            operation=MetricOperation.DEX,
            unit="dimensionless",
            value=Decimal("-0.54321"),
            decision_band=DecisionBand(
                Decimal("0.3"), "dimensionless", "synthetic test"
            ),
        ),
    )
    context = ScoreContext(
        {}, {}, {observation.observation_id: observation}, hostname="test"
    )

    report = render_score_report(
        (residual,),
        context=context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
    )

    assert "synthetic-independent-proxy" not in report
    assert "-0.54321" not in report
