"""Yakovlev-Parfenova 1980 residue rows, including the non-vacuum refusal."""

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
    assert "reason:loss_indexed_non_vacuum_gas_film=" in after
    assert "route:vacuum_free_evaporation=" in after
    assert "refused:sample_mass_not_stated=" in before
    assert "refused:loss_indexed_non_vacuum_gas_film=16" in after
    assert "refused:residue_pressure_channels_missing=" not in after
    assert "refused:residue_pressure_law_exponent_mismatch=39" in after
