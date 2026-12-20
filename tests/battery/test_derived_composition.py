"""Only the composition consumed by a numeric prediction earns a default."""

from dataclasses import replace
from decimal import Decimal

import pytest

from simulator.battery import score
from simulator.battery.enums import Engine, NoticeKind, PhaseRole, Quantity, ValenceValueForm
from simulator.battery.records import State
from tests.battery import factories as F
from tests.battery.test_knudsen_residue_predictions import extent_point
from tests.battery.test_mass_loss_fraction_scoring import mass_loss_rows, _richter_rep5_run
from tests.battery.test_t1243_feo_reference import migration, _context, _feo_rows, _DISTIN


def _check(result, derived):
    defaults = [
        n for n in result.notices
        if n.kind is NoticeKind.STATED_DEFAULT and n.stated_default.axis == "composition"
    ]
    assert len(defaults) == int(derived), result.notices


def _basis(state, derived):
    return State.of(replace(state.value, basis="derived_composition" if derived else "printed_oxides"))


def _identity(row, derived):
    state = _basis(row.identity.composition, derived)
    return replace(row, identity=replace(row.identity, composition=state))


def _sample(experiment, derived):
    initial = experiment.sample.initial_composition
    sample = replace(experiment.sample, initial_composition=replace(
        initial, state=_basis(initial.state, derived)
    ))
    return replace(experiment, sample=sample)


def test_closed_activity_consumes_derived_identity(migration, monkeypatch):
    source = next(row for row in _feo_rows(migration) if row.source_id == _DISTIN
                  and row.observation_id.endswith("distin1971_t1_1880_1_4"))

    def run(row):
        context = _context(migration)
        context.observations[row.observation_id] = row
        return score.compile_residual(row, Engine.OPENIMCC, context=context,
                                      comparison_ids={row.observation_id})[0]

    for row, derived in ((source, False), (_identity(source, True), True)):
        residual = run(row)
        assert residual.numeric is not None, residual
        _check(residual, derived)
    missing = replace(row, identity=replace(row.identity, composition=State.unknown("missing")))
    refused = run(missing)
    assert refused.refusal and refused.numeric is None
    _check(refused, False)
    monkeypatch.setattr(score, "derived_composition_notices", lambda *args: ())
    with pytest.raises(AssertionError):
        _check(run(row), True)
    assert run(missing).refusal == refused.refusal


@pytest.mark.parametrize("route", ["redox", "valence", "wall", "phase", "vapour"])
def test_identity_consumers(route):
    engine = Engine.INTERNAL_ANALYTICAL
    experiment = None
    if route == "redox":
        from tests.battery.test_redox_extract_scoring import _sossi_aithala_redox_context

        context, rows = _sossi_aithala_redox_context()
        row = rows["sossi-2020-magma-ocean-redox::sossi_2020_per_f_o2_1_xanes"]
        experiment = context.experiments[row.experiment_id]
        engine = Engine.OPENIMCC
    elif route == "valence":
        from tests.battery.test_oxide_valence_equilibrium import _basis as valence_basis, _melt, _valence_observation

        row = _valence_observation(
            "Ti", valence_basis(ValenceValueForm.RATIO, (4,), denominator=3),
            fo2_pa=Decimal("10"), composition=_melt(),
        )
    elif route == "wall":
        from tests.battery.test_wall_deposit_areal_rate_and_gas_volume import _areal_observation

        row = _areal_observation(formula="Mg", wall_temperature_K="700", observation_id="wall")
    elif route == "phase":
        from tests.battery.test_phase_composition_rows import _phase_identity

        identity = _phase_identity("SiO2", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, role=PhaseRole.MELT)
        row = F.observation("phase", "exp", identity, Decimal("5"))
        engine = Engine.MAGEMIN
    else:
        from tests.battery.test_score import _vapour_over_sample_form

        experiment, row = _vapour_over_sample_form("melt")
    for derived in (False, True):
        prediction = score.predict_with_engine(engine, _identity(row, derived), experiment=experiment)
        assert prediction.value is not None, prediction
        _check(prediction, derived)
    missing = replace(row, identity=replace(row.identity, composition=None), point_conditions={})
    refused = score.predict_with_engine(engine, missing, experiment=experiment)
    assert refused.refusal_reason and refused.value is None
    _check(refused, False)


def test_mass_loss_uses_sample(mass_loss_rows):
    row, experiment, *_ = mass_loss_rows
    for derived in (False, True):
        prediction = score.predict_with_engine(
            Engine.OPENIMCC, row, experiment=_sample(_richter_rep5_run(experiment), derived)
        )
        assert prediction.value is not None, prediction
        _check(prediction, derived)


@pytest.mark.engine_cache_off
def test_knudsen_uses_sample(extent_point):
    row, experiment, anchors = extent_point
    for derived in (False, True):
        context = score.ScoreContext({}, {experiment.experiment_id: _sample(experiment, derived)},
                                     {r.observation_id: r for r in (row, *anchors)})
        result, _ = score.compile_residual(row, Engine.INTERNAL_ANALYTICAL, context=context)
        assert result.numeric is not None, result.refusal
        _check(result, derived)
