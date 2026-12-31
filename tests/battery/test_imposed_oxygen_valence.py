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
