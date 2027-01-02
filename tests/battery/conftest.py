from __future__ import annotations

import pytest


@pytest.fixture
def _close_openimcc_worker_between_tests():
    from simulator.battery.residue import _close_openimcc_evaluation_worker

    _close_openimcc_evaluation_worker()
    yield _close_openimcc_evaluation_worker
    _close_openimcc_evaluation_worker()


@pytest.fixture
def historical_residue_alphas(monkeypatch):
    # Preserve the historical numerical controls for geometry, schedule, preheat,
    # exhaustion and loss-share accounting independently of the new d-277 selection rule.
    import simulator.battery.residue as residue

    monkeypatch.setattr(
        residue, "_mass_loss_sourced_alphas",
        lambda exp, doc, temp, **_: residue._experiment_alpha_fits(exp, doc, temp),
    )
