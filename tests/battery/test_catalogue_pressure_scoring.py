"""De Maria & Piacente (1973), pp. 175–176, Table I and reference 4."""

import pytest

from simulator.battery import score


@pytest.fixture(scope="module")
def context():
    return score.load_score_context(sources=["kems-022", "kems-023"])


@pytest.mark.parametrize("engine", [score.Engine.INTERNAL_ANALYTICAL, score.Engine.OPENIMCC])
@pytest.mark.parametrize("species,temperature", [("fe", 1400), ("sio", 1800)])
def test_only_direct_pressure_contributes_to_flagged_diagnostics(context, engine, species, temperature):
    # The 12022 comparison column quotes the earlier work. Only 10017
    # supplies a new measurement in this pair. Neither has a printed band.
    rows = []
    for column, sample in (("this_work", "10017"), ("quoted_demaria_1971", "12022")):
        token = f"_{species}_psat_table1_{column}::T={temperature}.0:row={sample}:"
        (observation,) = (o for key, o in context.observations.items() if token in key)
        residual, _ = score.compile_residual(observation, engine, context=context)
        assert residual.numeric is not None, residual.refusal
        assert not residual.score_eligible
        assert score.NoticeKind.COMPOSITION_FROM_SAMPLE_CATALOG in {
            notice.kind for notice in residual.notices
        }
        rows.append(residual)

    direct, quoted = rows
    assert "reference_measured_evidence" in quoted.exclusions
    assert "reference_measured_evidence" not in direct.exclusions

    assert any(n.reason == "evidence_class:quoted_attributed" for n in quoted.notices)
    payloads = [score.residual_to_plain(row) for row in rows]
    report = score._ScorePayloadAccumulator.from_rows(
        payloads, context=context, engines=(engine,)
    )
    for records in (
        score.flagged_stratum_rows(rows),
        score.flagged_stratum_payloads(payloads, (engine,)),
        report.flagged_records(),
    ):
        catalogue = next(
            row for row in records
            if row["stratum"] == score.FLAGGED_STRATUM_CATALOGUE_COMPOSITION
        )
        assert catalogue["n"] == 1
        assert float(catalogue["median_dex"]) == pytest.approx(float(direct.numeric.value))
        assert float(catalogue["rms_dex"]) == pytest.approx(abs(float(direct.numeric.value)))

    for records in (
        score.headline_records(rows, context=context, engines=(engine,)),
        report.headline_records(),
    ):
        assert all(row["n"] == 0 for row in records if row["tier"] == score.ALL_NUMERIC_TIER)


def test_1971_measured_catalogue_pressure_stays_flagged(context):
    (observation,) = (
        o for key, o in context.observations.items()
        if "demaria_1971_al2o_psat_table4::T=2060.0:row=12022:" in key
    )
    engine = score.Engine.OPENIMCC
    row, _ = score.compile_residual(observation, engine, context=context)
    assert row.numeric is not None
    assert not row.score_eligible
    assert score.FLAGGED_STRATUM_CATALOGUE_COMPOSITION in score.flagged_strata(row.notices)
    assert all(
        record["n"] == 0 for record in score.headline_rows(
            [row], context=context, engines=(engine,), tier=score.ALL_NUMERIC_TIER
        )
    )
