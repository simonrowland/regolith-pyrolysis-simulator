"""Hashimoto 1983 stays off the loss-indexed route.

A full INTERNAL_ANALYTICAL score of these residue rows took 349 CPU-s on
mac-studio-256-2 (request d1ce4a83, over the 300 s cap). That run's tally
was route not_loss_indexed for every residue row, 120 scored rows, all
refused hashimoto_internal_analytical_channels_missing, and the Knudsen
slot was not called. This test keeps the route check and does not repeat
that score.
"""

from __future__ import annotations

import warnings

from simulator.battery.enums import Quantity
from simulator.battery.migrate import Migrator
from simulator.battery.residue import loss_indexed_residue_decision
from tests.battery.test_loss_indexed_residue import ROOT

EXTRACT = "kems-015-hashimoto-1983.yaml"


def test_hashimoto_residue_rows_stay_off_the_loss_index() -> None:
    path = ROOT / "data" / "literature" / "extracts" / EXTRACT
    migrator = Migrator(ROOT)
    migrator._migrate_extract(path)
    migrator.finalize()
    result = migrator.result
    seen = 0
    for row in result.observations.values():
        if not row.identity.quantity.is_value:
            continue
        if row.identity.quantity.value is not Quantity.RESIDUE_COMPONENT_COMPOSITION:
            continue
        seen += 1
        experiment = result.experiments.get(row.experiment_id)
        decision = loss_indexed_residue_decision(
            experiment, row, result.observations.values()
        )
        assert decision.route == "not_loss_indexed", row.observation_id
    assert seen > 0
    warnings.warn(
        f"{EXTRACT} route:not_loss_indexed={seen} score_not_repeated cap=300",
        UserWarning,
    )
