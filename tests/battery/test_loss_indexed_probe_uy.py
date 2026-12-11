"""Ulyanov-Yakovlev 1981 residue rows, before and after the loss index.

The vacuum route is reached. With no printed fO2 the shared oxygen-balance
owner then refuses every row: the analytical FeO slope is ~1/2 and the
declared channel exponent is 0. That is the same typed refusal Markova
already returns, so this probe pins it instead of a numeric composition.
"""

from __future__ import annotations

import sys
import warnings

from tests.battery.test_loss_indexed_residue import score_residue_tally

EXTRACT = "ulyanov-yakovlev-1981-basalt-isothermal-vacuum.yaml"


def test_ulyanov_yakovlev_loss_indexed_census(monkeypatch) -> None:
    after = score_residue_tally(EXTRACT)
    before = score_residue_tally(EXTRACT, monkeypatch=monkeypatch, force_clock=True)
    sys.__stdout__.write(before + "\n" + after + "\n")
    sys.__stdout__.flush()
    warnings.warn(before, UserWarning)
    warnings.warn(after, UserWarning)
    assert "route:vacuum_free_evaporation=159" in after
    assert "refused:sample_mass_not_stated=" in before
    assert "refused:sample_mass_not_stated=" not in after
    assert "refused:residue_pressure_channels_missing=" not in after
    assert "refused:residue_pressure_law_exponent_mismatch=159" in after
    assert "status:refused=159" in after
    assert "numeric=" not in after


def test_ulyanov_openimcc_subset_is_numeric() -> None:
    """The full 159-row OpenIMCC census does not fit one gate.

    That census was 159 numeric and 31 calls, including the rows that
    used to refuse knudsen_inventory_negative. This pin scores one SiO2
    cell at the lowest, middle, and highest printed loss.
    """

    from tests.battery.test_loss_indexed_residue import (
        openimcc_subset_tally,
        ulyanov_openimcc_subset_ids,
    )

    tally = openimcc_subset_tally(EXTRACT, ulyanov_openimcc_subset_ids)
    sys.__stdout__.write(tally + "\n")
    sys.__stdout__.flush()
    warnings.warn(tally, UserWarning)
    assert "rows=3" in tally
    assert "numeric=3" in tally
    assert "no_band=3" in tally
    assert "refused:" not in tally
