"""De Maria & Piacente (1973), pp. 175–176, Table I and reference 4."""

import pytest

from simulator.battery import score


@pytest.fixture(scope="module")
def context():
    return score.load_score_context(sources=["kems-023-demaria-1973"])


@pytest.mark.parametrize("engine", [score.Engine.INTERNAL_ANALYTICAL, score.Engine.OPENIMCC])
@pytest.mark.parametrize("species,temperature", [("fe", 1400), ("sio", 1800)])
def test_catalogue_pressure_counts_once_as_flagged(context, engine, species, temperature):
    # The 12022 comparison column quotes the earlier work. Only 10017
    # supplies a new measurement in this pair. Neither has a printed band.
    rows = []
    for column, sample in (("this_work", "10017"), ("quoted_demaria_1971", "12022")):
        token = f"_{species}_psat_table1_{column}::T={temperature}.0:row={sample}:"
        observation, = (o for key, o in context.observations.items() if token in key)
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

    def counts(residual):
        records = score.headline_rows(
            [residual], context=context, engines=(engine,), tier=score.ALL_NUMERIC_TIER
        )
        record = next(row for row in records if row["rail"] == residual.rail.value)
        assert record["n_certified"] == record["n_score_eligible"] == 0
        return record["n_dex"], record["n_flagged"], record["n_no_band"]

    assert (counts(direct), counts(quoted)) == ((1, 1, 1), (0, 0, 0))
