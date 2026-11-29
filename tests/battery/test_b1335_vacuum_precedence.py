from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from simulator.battery import score
from simulator.battery.enums import Engine, ValueKind
from simulator.battery.fo2_ladder import resolve_row_fo2
from simulator.battery.identity import Identity, quantity_token
from simulator.battery.records import Composition, Located, Value
from simulator.battery.waypoints import VACUUM_PRESSURE_UPPER_BOUND_ROUTE
from simulator.state_types import State


FLOSS = "floss-1998-corundum-hibonite-evaporation-residues"
KEMS = "kems-010-richter-2007"


@pytest.fixture(scope="module")
def score_context():
    return score.load_score_context(sources=[FLOSS, KEMS])


def _row(context, source_id: str, marker: str):
    rows = [
        observation
        for observation in context.observations.values()
        if observation.source_id == source_id and marker in observation.observation_id
    ]
    assert len(rows) == 1
    return rows[0]


def _resolved(context, observation):
    identity = observation.identity
    assert isinstance(identity, Identity)
    quantity = quantity_token(identity)
    assert quantity is not None
    experiment = context.experiments.get(observation.experiment_id)
    bench = (
        None
        if experiment is None
        else score._bench_for_score(experiment, context.benches)
    )
    return resolve_row_fo2(experiment, bench, observation, quantity=quantity)


def test_floss_high_vacuum_atmosphere_uses_flagged_vacuum_default(score_context):
    observation = _row(
        score_context,
        FLOSS,
        "floss_1998_p005_t03_r03_c04_mh_7_al2o3",
    )

    resolved = _resolved(score_context, observation)

    assert resolved is not None
    assert resolved.route == "dp019_vacuum_boundary"
    assert resolved.policy is not None and resolved.policy.id == "DP-019"
    assert any(
        notice.policy is not None and notice.policy.id == "DP-019"
        for notice in resolved.notices
    )
    assert resolved.pressure_pa is not None and resolved.pressure_pa > Decimal(0)


def test_kems_langmuir_pressure_bound_beats_ambient_in_oxygen_request(score_context):
    observation = _row(
        score_context,
        KEMS,
        "richter_2007_mg_table1_mass_loss_fraction_R3-18",
    )
    pressure = (observation.point_conditions or {}).get("total_pressure_Pa")
    assert pressure is not None and pressure.state.is_value
    assert isinstance(pressure.state.value, Value)
    assert pressure.state.value.kind is ValueKind.BOUND

    resolved = _resolved(score_context, observation)

    assert resolved is not None
    assert resolved.route == VACUUM_PRESSURE_UPPER_BOUND_ROUTE
    assert resolved.route != "dp010_ambient_air_unprinted_atmosphere"

    identity = observation.identity
    assert isinstance(identity, Identity)
    quantity = quantity_token(identity)
    assert quantity is not None
    experiment = score_context.experiments.get(observation.experiment_id)
    bench = (
        None
        if experiment is None
        else score._bench_for_score(experiment, score_context.benches)
    )
    composition_state = identity.composition
    composition = (
        composition_state.value
        if composition_state is not None
        and composition_state.is_value
        and isinstance(composition_state.value, Composition)
        else None
    )
    temperature_state = identity.temperature_K
    temperature = (
        float(temperature_state.value)
        if temperature_state is not None and temperature_state.is_value
        else None
    )
    input_notices = []
    request = score._oxygen_input_request(
        engine=Engine.INTERNAL_ANALYTICAL,
        channel=quantity.value,
        sources=(),
        identity=identity,
        requested=identity.composition,
        quantity=quantity,
        composition_value=composition,
        input_notices=input_notices,
        observation=observation,
        experiment=experiment,
        bench=bench,
        temperature_K=temperature,
    )
    assert request.mode == "commanded"
    assert request.po2_bar == pytest.approx(resolved.po2_bar)


def test_explicit_ambient_air_remains_on_air_rung(score_context):
    observation = _row(
        score_context,
        FLOSS,
        "floss_1998_p005_t03_r03_c04_mh_7_al2o3",
    )
    conditions = dict(observation.point_conditions or {})
    atmosphere = conditions.get("atmosphere")
    assert isinstance(atmosphere, Located)
    conditions["atmosphere"] = replace(atmosphere, state=State.of("air"))
    ambient = replace(observation, point_conditions=conditions)

    resolved = _resolved(score_context, ambient)

    assert resolved is not None
    assert resolved.route == "score:DP-003"
    assert any(
        notice.policy is not None and notice.policy.id == "DP-003"
        for notice in resolved.notices
    )
