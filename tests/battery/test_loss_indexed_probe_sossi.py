"""Sossi 2019 keeps its declared residue predictor."""

from __future__ import annotations

import sys
import warnings

import pytest

from tests.battery.test_loss_indexed_residue import score_residue_tally

EXTRACT = "kems-012-sossi-2019.yaml"


def test_sossi_declared_residue_route_is_not_stolen(monkeypatch) -> None:
    def stolen(*_args, **_kwargs):
        raise AssertionError("loss-indexed slot stole a Sossi residue row")

    monkeypatch.setattr(
        "simulator.battery.score._knudsen_residue_prediction", stolen
    )
    try:
        after = score_residue_tally(EXTRACT)
    except AssertionError:
        raise
    except Exception as exc:
        pytest.fail(f"Sossi score failed: {exc}")
    sys.__stdout__.write(after + "\n")
    sys.__stdout__.flush()
    warnings.warn(after, UserWarning)
    assert "rows=" in after
