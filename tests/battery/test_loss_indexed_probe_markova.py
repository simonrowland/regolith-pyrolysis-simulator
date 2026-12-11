"""Markova 1984 stays on the Knudsen temperature-keyed route."""

from __future__ import annotations

import sys
import warnings

from tests.battery.test_loss_indexed_residue import score_residue_tally

EXTRACT = "kems-026-markova-1984.yaml"


def test_markova_loss_indexed_census_stays_knudsen() -> None:
    after = score_residue_tally(EXTRACT)
    sys.__stdout__.write(after + "\n")
    sys.__stdout__.flush()
    warnings.warn(after, UserWarning)
    assert "route:knudsen=" in after
    assert "route:vacuum_free_evaporation=" not in after
    assert "reason:loss_indexed_non_vacuum_gas_film=" not in after
