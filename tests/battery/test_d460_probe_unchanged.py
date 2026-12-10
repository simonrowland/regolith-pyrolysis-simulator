"""Zhang 2021 and Neuman 2026, one residue row each.

Neuman CaO is an already-scoring OpenIMCC residue row: numeric, and
match, mismatch, or no_band. Zhang SiO2 is the production refusal
imcc_component_outside_domain (Rb2O), pinned by
test_declared_routes_predict_and_flag_out_of_domain_charges. This file
does not require the new flags. It is not on the base commit, so it
runs on the candidate tree only.
"""

from __future__ import annotations

import sys
from pathlib import Path

from simulator.battery.enums import Engine, Rail, ResidualStatus
from simulator.battery.migrate import Migrator
from simulator.battery.score import ScoreContext, score_store

ROOT = Path(__file__).resolve().parents[2]
ROWS = {
    "zhang-2021-acsesc-si": (
        ROOT / "data/literature/extracts/zhang-2021-acsesc-si.yaml",
        "zhang-2021-acsesc-si::"
        "zhang_2021_table1_bas1400c15m_residue_composition::"
        "T=1673.15:row=bas1400c15m:h=5f66783a4627",
    ),
    "neuman-2026-levitation-k-isotopes": (
        ROOT / "data/literature/extracts/neuman-2026-levitation-k-isotopes.yaml",
        "neuman-2026-levitation-k-isotopes::"
        "neuman_2026_table_1_basalt_residue_oxide_composition::"
        "T=2073.15:row=3\u201312:h=45468e6f08f6",
    ),
}


def test_two_scoring_sources_stay_numeric() -> None:
    lines = []
    for label, (path, observation_id) in ROWS.items():
        migrator = Migrator(ROOT)
        migrator._migrate_extract(path)
        migrator.finalize()
        result = migrator.result
        row = result.observations[observation_id]
        context = ScoreContext(
            works=result.works,
            experiments=result.experiments,
            observations={observation_id: row},
            root=ROOT,
        )
        residuals, _candidates = score_store(
            context,
            engines=(Engine.OPENIMCC,),
            rail=Rail.RESIDUE_COMPOSITION,
        )
        found = [item for item in residuals if item.reference == observation_id]
        assert len(found) == 1
        residual = found[0]
        detail = {} if residual.refusal is None else (residual.refusal.detail or {})
        reason = str(detail.get("reason") or "")
        number = None if residual.numeric is None else residual.numeric.value
        if label == "zhang-2021-acsesc-si":
            assert number is None
            assert reason == "imcc_component_outside_domain"
        else:
            assert number is not None
            assert residual.status in {
                ResidualStatus.MATCH,
                ResidualStatus.MISMATCH,
                ResidualStatus.NO_BAND,
            }
        lines.append(
            f"{label}\t{observation_id}\t{residual.status.value}\t"
            f"{'numeric=' + str(number) if number is not None else 'refused=' + reason}"
        )
    sys.__stdout__.write("\n".join(lines) + "\n")
    sys.__stdout__.flush()
