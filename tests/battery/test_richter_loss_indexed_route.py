"""Richter 2007 residue rows: a printed loss outranks the duration clock.

The loss-indexed owner already returns vacuum free evaporation when a
Table 1 row has a sibling mass-loss fraction. The scorer used to call
the Richter duration clock first. These tests pin that the clock runs
only after that owner declines.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from simulator.battery.enums import (
    QUANTITY_UNITS,
    Authority,
    Engine,
    ExecutionState,
    Quantity,
    Rail,
)
from simulator.battery.identity import quantity_token
from simulator.battery.migrate import Migrator
from simulator.battery.records import Execution
from simulator.battery.residue import (
    LossIndexedResidueDecision,
    _select_loss_indexed_extent,
    loss_indexed_residue_decision,
    predict_knudsen_residue_composition,
)
from simulator.battery.score import (
    ENGINE_CHANNELS,
    ENGINE_COEFFICIENT_SOURCES,
    EnginePrediction,
    ScoreContext,
    point_magnitude,
    score_store,
)

ROOT = Path(__file__).resolve().parents[2]
EXTRACT = ROOT / "data" / "literature" / "extracts" / "kems-010-richter-2007.yaml"
POSITIVE_LOSS = "cai-r3-10"
NO_ANCHOR = "cai-r-13"
ZERO_LOSS = "cai-r3-2"


def _load():
    migrator = Migrator(ROOT)
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    return migrator.result


def _key(row) -> str:
    return (row.experiment_id or "").rsplit("::", 1)[-1]


def _context_for(result, keys: set[str]):
    keep = {
        row.observation_id
        for row in result.observations.values()
        if row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and _key(row) in keys
    }
    observations = {
        obs_id: row
        for obs_id, row in result.observations.items()
        if obs_id in keep
        or not (
            row.identity.quantity.is_value
            and row.identity.quantity.value
            is Quantity.RESIDUE_COMPONENT_COMPOSITION
        )
    }
    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=observations,
        root=ROOT,
    )
    return context, keep


def _row(result, key: str, formula: str):
    return next(
        row
        for row in result.observations.values()
        if _key(row) == key
        and quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and row.identity.species.formula == formula
    )


def _sentinel(
    reference, engine, evidence: str, refusal_detail=None
) -> EnginePrediction:
    return EnginePrediction(
        engine=engine,
        channel=ENGINE_CHANNELS[engine],
        execution=Execution(
            state=ExecutionState.PRODUCED,
            call_evidence=evidence,
        ),
        value=point_magnitude(reference.value),
        unit=QUANTITY_UNITS[Quantity.RESIDUE_COMPONENT_COMPOSITION],
        authority=Authority.BRIDGE,
        coefficient_sources=ENGINE_COEFFICIENT_SOURCES[engine],
        identity=reference.identity,
        refusal_detail=refusal_detail if refusal_detail is not None else {},
    )


def _stub_predictors(called: list[tuple[str, str]]):
    """Stubs whose parameters accept the production call, including cache=None."""

    def knudsen(
        context, reference, engine, cache=None, *, trajectory_cache=None
    ):
        called.append(("knudsen", reference.observation_id))
        return _sentinel(
            reference, engine, f"{engine.value}:knudsen_residue_extent"
        )

    def clock(context, reference, engine, cache=None):
        called.append(("clock", reference.observation_id))
        return _sentinel(
            reference,
            engine,
            f"{engine.value}:richter-residue:{reference.experiment_id}",
            refusal_detail={
                "residue_identity_conditions": {
                    "total_pressure_Pa": "0.1",
                    "fO2_consumed": False,
                },
            },
        )

    return knudsen, clock


@pytest.fixture(scope="module")
def richter():
    return _load()


def test_printed_loss_uses_the_loss_indexed_owner_and_the_clock_is_the_decline(
    monkeypatch, richter
):
    """Restoring the Richter-first call fails this test.

    r3-10 prints 32% loss, so the owner claims it. r-13 prints no loss
    anchor, so the owner declines and the duration clock remains.
    """

    import simulator.battery.score as score_module

    result = richter
    positive = _row(result, POSITIVE_LOSS, "SiO2")
    unanchored = _row(result, NO_ANCHOR, "SiO2")
    pool = result.observations.values()
    assert (
        loss_indexed_residue_decision(
            result.experiments[positive.experiment_id], positive, pool
        ).route
        == "vacuum_free_evaporation"
    )
    assert (
        loss_indexed_residue_decision(
            result.experiments[unanchored.experiment_id], unanchored, pool
        ).route
        == "not_loss_indexed"
    )
    called: list[tuple[str, str]] = []
    knudsen, clock = _stub_predictors(called)
    monkeypatch.setattr(score_module, "_knudsen_residue_prediction", knudsen)
    monkeypatch.setattr(score_module, "_richter_residue_prediction", clock)
    context, keep = _context_for(result, {POSITIVE_LOSS, NO_ANCHOR})
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    by_id = {}
    for residual in residuals:
        reference = result.observations.get(residual.reference)
        if reference is None or reference.observation_id not in keep:
            continue
        by_id[reference.observation_id] = residual
    assert len(by_id) == 8
    for obs_id, residual in by_id.items():
        row = result.observations[obs_id]
        evidence = residual.execution.call_evidence or ""
        if _key(row) == POSITIVE_LOSS:
            assert evidence.endswith(":knudsen_residue_extent")
            assert "richter-residue" not in evidence
            # The sentinel value is the compared candidate.
            assert residual.numeric is not None
            assert residual.numeric.value == Decimal("0")
        else:
            # r-13 has no printed loss, so the clock is selected. With the
            # clock's residue identity conditions, fO2 is not the refusal:
            # the row has no located sample mass.
            assert ":richter-residue:" in evidence
            assert residual.numeric is None
            assert residual.refusal is not None
            assert residual.refusal.reason.value == "identity_unknown"
            assert residual.refusal.detail["fields"] == ["sample_mass_kg"]
    positive_ids = {
        obs_id
        for obs_id, row in result.observations.items()
        if obs_id in keep and _key(row) == POSITIVE_LOSS
    }
    assert {obs_id for kind, obs_id in called if kind == "knudsen"} == positive_ids
    assert not any(
        kind == "clock" and obs_id in positive_ids for kind, obs_id in called
    )


def test_mutating_the_owner_to_decline_restores_the_richter_clock(
    monkeypatch, richter
):
    """The old rule. Forcing the owner to decline must bring the clock back."""

    import simulator.battery.residue as residue
    import simulator.battery.score as score_module

    called: list[tuple[str, str]] = []
    knudsen, clock = _stub_predictors(called)
    monkeypatch.setattr(
        residue,
        "loss_indexed_residue_decision",
        lambda *_args, **_kwargs: LossIndexedResidueDecision("not_loss_indexed"),
    )
    monkeypatch.setattr(score_module, "_knudsen_residue_prediction", knudsen)
    monkeypatch.setattr(score_module, "_richter_residue_prediction", clock)
    context, keep = _context_for(richter, {POSITIVE_LOSS})
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    matched = [
        residual
        for residual in residuals
        if residual.reference in keep
    ]
    assert len(matched) == 4
    assert [kind for kind, _obs_id in called].count("clock") == 4
    assert "knudsen" not in [kind for kind, _obs_id in called]
    for residual in matched:
        assert ":richter-residue:" in (residual.execution.call_evidence or "")


def test_zero_printed_loss_predicts_the_start_composition(monkeypatch, richter):
    """A printed loss of 0 is the start. The integrator path stays 0 < x < 1."""

    import simulator.battery.residue as residue

    result = richter
    row = _row(result, ZERO_LOSS, "SiO2")
    experiment = result.experiments[row.experiment_id]
    pool = result.observations.values()
    decision = loss_indexed_residue_decision(experiment, row, pool)
    assert decision.route == "vacuum_free_evaporation"
    extent = _select_loss_indexed_extent(row, pool)
    assert extent.target == 0.0

    def integrator_must_not_run(initial, channels, pressure_model, **kwargs):
        raise AssertionError("zero printed loss must not call the integrator")

    monkeypatch.setattr(
        residue,
        "integrate_knudsen_residue_inventory",
        integrator_must_not_run,
    )
    predicted = predict_knudsen_residue_composition(
        "openimcc", row, experiment, pool
    )
    start = residue._initial_oxide_wt_percent(experiment.sample, row)
    assert predicted["notices"] == ()
    assert predicted["composition_wt_pct"] == {
        oxide: float(weight) for oxide, weight in start.items()
    }
    context, keep = _context_for(result, {ZERO_LOSS})
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    matched = [
        residual for residual in residuals if residual.reference in keep
    ]
    assert len(matched) == 4
    for residual in matched:
        reference = result.observations[residual.reference]
        formula = reference.identity.species.formula
        evidence = residual.execution.call_evidence or ""
        assert evidence == "openimcc:knudsen_residue_extent"
        assert residual.numeric is not None
        assert residual.refusal is None
        printed = point_magnitude(reference.value)
        # Residual is the owner's start minus the printed oxide. R3-2's
        # printed oxides are this charge's t=0 analysis; the start is the
        # shared sample.initial_composition, so the difference is not zero.
        assert residual.numeric.value == Decimal(str(start[formula])) - printed
        assert not any(
            "melt_well_mixed_assumed" in notice.reason
            or "thermal_schedule.method" in notice.reason
            for notice in residual.notices
        )


def test_openimcc_r3_10_is_scored_at_the_printed_loss(monkeypatch, richter):
    """One CMAS run. Four oxides share one integration. Under a gate cap."""

    import simulator.battery.residue as residue
    from simulator.melt_backend.openimcc_bridge import imported_openimcc_commit

    assert imported_openimcc_commit() == (
        "66ec4a3d8fd4c0741ca2fdf9cf0569d4daec7d84"
    )
    result = richter
    sample = _row(result, POSITIVE_LOSS, "SiO2")
    target = _select_loss_indexed_extent(
        sample, result.observations.values()
    ).target
    # Table 1 R3-10 mass_loss_pct 32.0, migrated to a fraction.
    assert target == pytest.approx(0.32)
    recorded: list[float] = []
    real = residue.integrate_knudsen_residue_inventory

    def record(initial, channels, pressure_model, **kwargs):
        recorded.append(float(kwargs["measured_mass_loss_fraction"]))
        return real(initial, channels, pressure_model, **kwargs)

    monkeypatch.setattr(residue, "integrate_knudsen_residue_inventory", record)
    context, keep = _context_for(result, {POSITIVE_LOSS})
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    matched = [
        residual
        for residual in residuals
        if residual.reference in keep
    ]
    assert len(matched) == 4
    assert recorded
    assert all(item == pytest.approx(target) for item in recorded)
    # OpenIMCC wt% at the printed 32% loss. Model minus the printed oxide.
    predicted_wt_pct = {
        "MgO": 6.71502527,
        "Al2O3": 28.51096173,
        "SiO2": 30.81376147,
        "CaO": 33.96025153,
    }
    for residual in matched:
        reference = result.observations[residual.reference]
        formula = reference.identity.species.formula
        evidence = residual.execution.call_evidence or ""
        assert evidence == "openimcc:knudsen_residue_extent"
        assert residual.numeric is not None
        assert residual.status.value == "no_band"
        printed = float(point_magnitude(reference.value))
        assert float(residual.numeric.value) == pytest.approx(
            predicted_wt_pct[formula] - printed, rel=1e-6
        )
