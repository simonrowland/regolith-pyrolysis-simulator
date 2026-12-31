"""Imposed-oxygen valence in iron-free melts."""

from pathlib import Path

import pytest

from simulator.battery import score
from tests.battery.factories import migrate_one_extract


@pytest.mark.parametrize(
    "source, element",
    [
        ("berry-2006-chromium-composition", "Cr"),
        ("berry-oneill-2004-chromium-xanes", "Cr"),
        ("gca-366-210-berry-2024", "Ti"),
        ("tranell-2000-silica-activity-titanium", "Ti"),
        ("schreiber-haskin-1976-plsc7-chromium-in-basalts", "Cr"),
    ],
)
def test_imposed_oxygen_without_iron(source, element):
    pytest.importorskip("openimcc")
    root = Path(__file__).resolve().parents[2]
    migration = migrate_one_extract(root, root / "data/literature/extracts" / f"{source}.yaml")
    migration.finalize()
    row = next(
        o for o in migration.result.observations.values()
        if score.quantity_token(o.identity) is score.Quantity.VALENCE_RATIO
        and o.identity.species.formula == element
        and score._openimcc_candidate_valence_fields(o.identity) is not None
    )
    prediction = score.predict_with_engine(
        score.Engine.OPENIMCC, row, experiment=migration.result.experiments[row.experiment_id],
    )
    assert prediction.value is not None, prediction.refusal_detail
    assert prediction.value > 0
    assert prediction.authority is not score.Authority.CERTIFIED
    reasons = " ".join(n.reason for n in prediction.notices)
    assert "quench" in reasons and "1%" in reasons


def test_nominal_titanium_uses_only_resolved_gas_couples():
    pytest.importorskip("openimcc")
    context = score.load_score_context(sources=("johnston-1965",))
    rows = [
        o for o in context.observations.values()
        if "johnston_1965_t1_ti_" in o.observation_id and o.observation_id.endswith("::valence_ratio")
    ]
    assert len(rows) == 7
    for row in rows:
        prediction = score.predict_with_engine(
            score.Engine.OPENIMCC, row, experiment=context.experiments[row.experiment_id],
        )
        if "_r03::" in row.observation_id:
            assert prediction.refusal_detail["input"] == "printed_fO2"
            continue
        assert prediction.value is not None, prediction.refusal_detail
        assert 0 < prediction.value < 1
        reasons = " ".join(n.reason for n in prediction.notices)
        assert "Nominal total Ti" in reasons
        assert "gas_couple" in reasons or "log10_fo2_c_co_bar" in reasons
