"""Yakovlev-Parfenova 1980 residue rows.

Anchor-free high totals stay on the time clock. Anchored vacuum rows
take the loss-indexed route.
"""

from __future__ import annotations

import sys
import warnings

from tests.battery.test_loss_indexed_residue import score_residue_tally

EXTRACT = "yakovlev-parfenova-1980-impactite-melt-vaporization.yaml"


def test_yakovlev_parfenova_loss_indexed_census(monkeypatch) -> None:
    after = score_residue_tally(EXTRACT)
    before = score_residue_tally(EXTRACT, monkeypatch=monkeypatch, force_clock=True)
    sys.__stdout__.write(before + "\n" + after + "\n")
    sys.__stdout__.flush()
    warnings.warn(before, UserWarning)
    warnings.warn(after, UserWarning)
    # The 16 high printed totals have no loss anchor, so they stay on the
    # time clock. The 39 anchored vacuum rows still refuse the IA exponent.
    assert "reason:loss_indexed_non_vacuum_gas_film=" not in after
    assert "route:not_loss_indexed=46" in after
    assert "route:vacuum_free_evaporation=39" in after
    assert "refused:sample_mass_not_stated=" in before
    assert "refused:residue_pressure_channels_missing=" not in after
    assert "refused:residue_pressure_law_exponent_mismatch=39" in after


def test_yakovlev_openimcc_subset_pins_the_numeric_split() -> None:
    """38 numeric OpenIMCC rows do not fit one gate.

    The 16 high-total rows have no printed loss, so they stay on the
    time clock and never reach OpenIMCC. One vacuum condition is
    scored: granite at 2000 °C. SiO2 on that point is numeric. MnO on
    that point is the channel_missing score hole. The other 37 numeric
    rows are the same route and are not re-scored here.
    """

    from tests.battery.test_loss_indexed_residue import (
        openimcc_subset_tally,
        yakovlev_openimcc_subset_ids,
    )

    tally = openimcc_subset_tally(EXTRACT, yakovlev_openimcc_subset_ids)
    sys.__stdout__.write(tally + "\n")
    sys.__stdout__.flush()
    warnings.warn(tally, UserWarning)
    assert "rows=2" in tally
    assert "loss_indexed_non_vacuum_gas_film" not in tally
    assert "refused:channel_missing=1" in tally
    assert "numeric=1" in tally
    assert "no_band=1" in tally
