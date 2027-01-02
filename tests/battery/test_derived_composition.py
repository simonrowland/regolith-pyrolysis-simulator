"""Only the composition consumed by a numeric prediction earns a default."""

from dataclasses import replace
from decimal import Decimal

import pytest

from simulator.battery import score
from simulator.battery.enums import (
    Engine, EvidenceClass, MethodToken, NoticeKind, PhaseRole, Quantity, RefusalReason, ValenceValueForm,
)
from simulator.battery.records import State
from tests.battery import factories as F
from tests.battery.test_knudsen_residue_predictions import extent_point
from tests.battery.test_melt_activity_requirements import _case, _composition
from tests.battery.test_mass_loss_fraction_scoring import mass_loss_rows, _richter_rep5_run
from tests.battery.test_t1243_feo_reference import migration, _context, _feo_rows, _DISTIN


def _check(result, derived):
    defaults = [
        n for n in result.notices
        if n.kind is NoticeKind.STATED_DEFAULT and n.stated_default.axis == "composition"
    ]
    assert len(defaults) == int(derived), result.notices


def _check_prediction(prediction, derived):
    if derived is None:
        assert prediction.value is None and prediction.refusal_reason
    else:
        assert prediction.value is not None, prediction.refusal_detail
    _check(prediction, bool(derived))


def _basis(state, derived):
    return State.of(replace(state.value, basis="derived_composition" if derived else "printed_oxides"))


def _identity(row, derived):
    state = _basis(row.identity.composition, derived)
    return replace(row, identity=replace(row.identity, composition=state))


def _sample(experiment, derived):
    if derived is None:
        return replace(experiment, sample=replace(experiment.sample, initial_composition=None))
    initial = experiment.sample.initial_composition
    sample = replace(experiment.sample, initial_composition=replace(
        initial, state=_basis(initial.state, derived)
    ))
    return replace(experiment, sample=sample)


def test_closed_activity_consumes_derived_identity(migration, monkeypatch):
    source = next(row for row in _feo_rows(migration) if row.source_id == _DISTIN
                  and row.observation_id.endswith("distin1971_t1_1880_1_4"))

    def run(row):
        context = replace(_context(migration), observations={**migration.observations, row.observation_id: row})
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


@pytest.mark.parametrize("route", ["redox", "valence", "wall", "phase", "catalog", "vapour"])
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
        melt = _composition(("SiO2", "0.5"), ("CaO", "0.3"), ("Al2O3", "0.2"))
        identity = replace(identity, composition=State.of(melt), temperature_K=State.of(Decimal("1900")))
        row = F.observation("phase", "exp", identity, Decimal("5"))
        engine = Engine.THERMOENGINE
    elif route == "catalog":
        identity = replace(
            F.psat_identity("Si", T_K=Decimal("2100")),
            quantity=Quantity.P_PARTIAL,
            composition=State.of(_composition(("SiO2", "1"))),
            reservoir=None, reaction=None, reference_state=None,
            fO2_Pa=State.of(Decimal("1e-3")),
        )
        row = F.observation("catalog", "exp", identity, Decimal("1"))
        engine = Engine.CATALOG_EVALUATOR
    else:
        from tests.battery.test_score import _vapour_over_sample_form

        experiment, row = _vapour_over_sample_form("melt")
    for derived in (False, True):
        prediction = score.predict_with_engine(engine, _identity(row, derived), experiment=experiment)
        _check_prediction(prediction, derived)
    missing = replace(row, identity=replace(row.identity, composition=None), point_conditions={})
    refused = score.predict_with_engine(engine, missing, experiment=experiment)
    assert refused.refusal_reason and refused.value is None
    _check(refused, False)


def test_mass_loss_uses_sample(mass_loss_rows):
    row, experiment, *_ = mass_loss_rows
    for derived in (False, True, None):
        prediction = score.predict_with_engine(
            Engine.OPENIMCC, row, experiment=_sample(_richter_rep5_run(experiment), derived)
        )
        _check_prediction(prediction, derived)


@pytest.mark.engine_cache_off
def test_knudsen_uses_sample(extent_point):
    row, experiment, anchors = extent_point
    for derived in (False, True, None):
        context = score.ScoreContext({}, {experiment.experiment_id: _sample(experiment, derived)},
                                     {r.observation_id: r for r in (row, *anchors)})
        result, _ = score.compile_residual(row, Engine.INTERNAL_ANALYTICAL, context=context)
        if derived is None:
            assert result.numeric is None and result.refusal
        else:
            assert result.numeric is not None, result.refusal
        _check(result, bool(derived))


@pytest.mark.parametrize("source", ["identity", "sample"])
def test_activity_uses_generated_route(source):
    composition = _composition(("SiO2", "0.5"), ("CaO", "0.3"), ("Al2O3", "0.2"))
    for derived in (False, True, None):
        selected = _basis(State.of(composition), derived).value if derived is not None else None
        experiment, bench, row = _case(
            composition=selected if source == "sample" or derived is None else _basis(State.of(composition), not derived).value,
            identity_composition=selected,
            formula="SiO2",
        )
        if source == "sample":
            row = replace(row, identity=replace(row.identity, composition=None))
        prediction = score.predict_with_engine(
            Engine.INTERNAL_ANALYTICAL, row, experiment=experiment, bench=bench
        )
        _check_prediction(prediction, derived)


@pytest.mark.parametrize("source", ["identity", "sample"])
def test_langmuir_start(source):
    from tests.battery.test_langmuir_residue_predictions import NEUMAN_CAO, NEUMAN_SOURCE

    context = score.load_score_context(sources=(NEUMAN_SOURCE,))
    row = context.observations[NEUMAN_CAO]
    experiment = context.experiments[row.experiment_id]
    weights, locator, _ = score._starting_oxide_weights(row, experiment)
    oxides, _ = score._oxide_charge_omitting_printed_ppm(weights)
    start = score.wt_pct_to_mole_fraction(oxides)
    for derived in (False, True, None):
        state = _basis(State.of(start), derived) if derived is not None else None
        initial = score.Located(state, locator) if state else None
        sample = replace(experiment.sample, initial_composition=initial)
        context.experiments[row.experiment_id] = replace(experiment, sample=sample)
        reference = replace(
            row,
            identity=replace(row.identity, composition=state if source == "identity" else None),
            point_conditions={k: v for k, v in row.point_conditions.items() if k != "starting_composition"},
        )
        prediction = score._langmuir_residue_prediction(
            context, reference, Engine.OPENIMCC, {}, congruent_vacuum_preset=True
        )
        _check_prediction(prediction, derived)


@pytest.fixture
def numberless_activity(monkeypatch):
    composition = _composition(("SiO2", "0.5"), ("CaO", "0.3"), ("Al2O3", "0.2"))
    experiment, bench, row = _case(
        composition=_basis(State.of(composition), True).value, formula="SiO2"
    )
    experiment = replace(experiment, method=State.of(MethodToken.EMF_CELL))
    row = replace(row, evidence=replace(row.evidence, class_=State.of(EvidenceClass.MEASURED_DIRECT)))
    monkeypatch.setattr("simulator.chemistry.melt_activity.melt_oxide_activity", lambda *a, **kw: None)

    def predict():
        return score.predict_with_engine(
            Engine.INTERNAL_ANALYTICAL, row, experiment=experiment, bench=bench
        )

    return row, experiment, predict


def test_ready_activity_without_value_has_no_composition_default(numberless_activity):
    _, _, predict = numberless_activity
    prediction = predict()
    assert prediction.refusal_reason is RefusalReason.IDENTITY_INCOMPLETE
    assert prediction.refusal_detail["reason"] == "melt_activity_missing_composition"
    _check_prediction(prediction, None)


def test_composition_disclosure_preserves_measured_refusals(numberless_activity, monkeypatch):
    row, experiment, predict = numberless_activity
    context = score.ScoreContext({}, {row.experiment_id: experiment}, {row.observation_id: row})

    def census():
        residual, _ = score.compile_residual(
            row, Engine.INTERNAL_ANALYTICAL, context=context, prediction=predict()
        )
        assert residual.refusal and residual.numeric is None
        count = sum(item["n_refused"] for item in score.headline_rows([residual], context=context))
        assert count == 1, (residual.rail, residual.notices)
        return count

    disclosed = census()
    monkeypatch.setattr(score, "derived_composition_notices", lambda *args: ())
    assert disclosed == census() == 1


def test_richter_projection_refusals_do_not_inherit_mass_loss_default(mass_loss_rows):
    row, experiment, *_ = mass_loss_rows
    context = score.load_score_context(sources=(row.source_id,))
    reference = next(
        r for r in context.observations.values()
        if r.experiment_id == row.experiment_id
        and score.quantity_token(r.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and r.identity.species.formula == "MgO"
    )
    engine = Engine.OPENIMCC
    prediction = score.predict_with_engine(
        engine, row, experiment=_sample(_richter_rep5_run(experiment), True)
    )
    _check_prediction(prediction, True)
    cache = {}
    # The shared run is keyed on its coefficient and transport decision. Use the
    # scorer's own key, or it misses this entry and integrates a real value.
    selection = (score._yield_alpha_cache_key(reference, context.experiments[reference.experiment_id]),)
    for trajectory in ([], [{}], [{"residue_wt_pct": {"MgO": 1}}]):
        score._residue_prediction_cache_entry(
            cache, row.source_id, engine, selection,
            value={row.experiment_id: replace(prediction, refusal_detail={"trajectory": trajectory})},
        )
        _check_prediction(score._richter_residue_prediction(context, reference, engine, cache), None)
