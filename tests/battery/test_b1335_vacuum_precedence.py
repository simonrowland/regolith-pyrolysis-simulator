from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from simulator.battery import score
from simulator.battery.enums import Engine, MethodToken, ValueKind
from simulator.battery.fo2_ladder import (
    _kress_pressure_bar,
    resolve_row_fo2,
)
from simulator.battery.identity import Identity, quantity_token
from simulator.battery.records import Composition, Located, Value
from simulator.battery.waypoints import (
    _is_vacuum_fO2_evidence,
    vacuum_bound_pressure_pa,
)
from simulator.state_types import State


FLOSS = "floss-1998-corundum-hibonite-evaporation-residues"
KEMS = "kems-010-richter-2007"
SOSSI = "kems-012-sossi-2019"


@pytest.fixture(scope="module")
def score_context():
    return score.load_score_context(sources=[FLOSS, KEMS, SOSSI])


def _row(context, source_id: str, marker: str):
    rows = [
        observation
        for observation in context.observations.values()
        if observation.source_id == source_id and marker in observation.observation_id
    ]
    assert len(rows) == 1
    return rows[0]


def _resolved(context, observation, experiment_override=None):
    identity = observation.identity
    assert isinstance(identity, Identity)
    quantity = quantity_token(identity)
    assert quantity is not None
    experiment = experiment_override or context.experiments.get(observation.experiment_id)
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


@pytest.mark.parametrize(
    "marker",
    [
        "richter_2007_mg_table1_mass_loss_fraction_R-2",
        "richter_2007_mg_table1_mass_loss_fraction_R3-18",
    ],
)
def test_kems_chamber_pressure_bound_is_context_and_vacuum_default(
    score_context, marker
):
    observation = _row(
        score_context,
        KEMS,
        marker,
    )
    pressure = (observation.point_conditions or {}).get("total_pressure_Pa")
    assert pressure is not None and pressure.state.is_value
    assert isinstance(pressure.state.value, Value)
    assert pressure.state.value.kind is ValueKind.BOUND

    resolved = _resolved(score_context, observation)

    assert resolved is not None
    assert resolved.route == "dp019_vacuum_boundary"
    assert resolved.policy is not None and resolved.policy.id == "DP-019"
    assert resolved.original_reason is not None
    experiment = score_context.experiments[observation.experiment_id]
    bench = score._bench_for_score(experiment, score_context.benches)
    assert vacuum_bound_pressure_pa(experiment, bench, observation) is None
    assert "NOT IMAGE-CHECKED" in resolved.original_reason
    assert "sample-transfer basis" in resolved.original_reason
    policy_notice = next(
        notice for notice in resolved.notices
        if notice.policy is not None and notice.policy.id == "DP-019"
    )
    assert "NOT IMAGE-CHECKED" in policy_notice.reason

    identity = observation.identity
    assert isinstance(identity, Identity)
    quantity = quantity_token(identity)
    assert quantity is not None
    experiment = score_context.experiments.get(observation.experiment_id)
    bench = None if experiment is None else score._bench_for_score(experiment, score_context.benches)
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


def test_located_air_precedes_vacuum_method_default(score_context):
    observation = _row(
        score_context,
        FLOSS,
        "floss_1998_p005_t03_r03_c04_mh_7_al2o3",
    )
    experiment = score_context.experiments[observation.experiment_id]
    experiment = replace(
        experiment, method=State.of(MethodToken.KNUDSEN_EFFUSION)
    )
    conditions = dict(observation.point_conditions or {})
    atmosphere = conditions.get("atmosphere")
    assert isinstance(atmosphere, Located)
    conditions["atmosphere"] = replace(atmosphere, state=State.of("air"))
    ambient = replace(observation, point_conditions=conditions)

    resolved = _resolved(score_context, ambient, experiment)

    assert resolved is not None
    assert resolved.route == "score:DP-003"
    assert any(
        notice.policy is not None and notice.policy.id == "DP-003"
        for notice in resolved.notices
    )


@pytest.mark.parametrize(
    "atmosphere",
    [
        "sample was not under vacuum",
        "historical vacuum apparatus",
        "argon flow at reduced pressure",
    ],
)
def test_explicit_nonvacuum_atmosphere_controls_rung_and_kress_pressure(
    score_context, atmosphere
):
    observation = _row(
        score_context,
        FLOSS,
        "floss_1998_p005_t03_r03_c04_mh_7_al2o3",
    )
    conditions = dict(observation.point_conditions or {})
    conditions.pop("fO2_log", None)
    conditions.pop("total_pressure_Pa", None)
    conditions["atmosphere"] = Located(State.of(atmosphere))
    identity = replace(
        observation.identity,
        total_pressure_Pa=State.unknown("no pressure printed for Kress fallback"),
    )
    observation = replace(observation, identity=identity, point_conditions=conditions)
    experiment = score_context.experiments[observation.experiment_id]
    experiment = replace(
        experiment,
        method=State.of(MethodToken.LANGMUIR_FREE_EVAPORATION),
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=Located(
                State.unknown("no pressure printed for Kress fallback")
            ),
        ),
    )

    assert not _is_vacuum_fO2_evidence(experiment, observation)
    resolved = _resolved(score_context, observation, experiment)
    assert resolved is not None
    assert resolved.route == "dp010_ambient_air_unprinted_atmosphere"
    assert _kress_pressure_bar(experiment, None, observation, identity)[1] == (
        "DP-001_assumed_pressure"
    )


def test_run_text_saying_not_under_vacuum_vetoes_langmuir_default(score_context):
    observation = _row(
        score_context,
        FLOSS,
        "floss_1998_p005_t03_r03_c04_mh_7_al2o3",
    )
    conditions = dict(observation.point_conditions or {})
    conditions.pop("atmosphere", None)
    conditions.pop("fO2_log", None)
    conditions.pop("total_pressure_Pa", None)
    identity = replace(
        observation.identity,
        total_pressure_Pa=State.unknown("no pressure printed for Kress fallback"),
    )
    observation = replace(observation, identity=identity, point_conditions=conditions)
    experiment = score_context.experiments[observation.experiment_id]
    experiment = replace(
        experiment,
        method=State.of(MethodToken.LANGMUIR_FREE_EVAPORATION),
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=Located(
                State.unknown("no pressure printed for Kress fallback")
            ),
            cell_internal_pressure_note=Located(
                State.of("sample was not under vacuum")
            ),
        ),
    )

    assert not _is_vacuum_fO2_evidence(experiment, observation)
    resolved = _resolved(score_context, observation, experiment)
    assert resolved is not None
    assert resolved.route == "dp010_ambient_air_unprinted_atmosphere"
    assert _kress_pressure_bar(experiment, None, observation, identity)[1] == (
        "DP-001_assumed_pressure"
    )


def test_sossi_co_co2_printed_oxygen_precedes_langmuir_default(score_context):
    candidates = []
    for observation in score_context.observations.values():
        if observation.source_id != SOSSI:
            continue
        experiment = score_context.experiments[observation.experiment_id]
        control = experiment.fO2_control
        buffer = None if control is None else control.buffer
        channel = None if control is None else control.channel
        if (
            buffer is None
            or not buffer.state.is_value
            or channel is None
            or not channel.is_value
            or getattr(channel.value, "value", channel.value) != "gas_mix"
        ):
            continue
        if (
            experiment.method.is_value
            and experiment.method.value is MethodToken.LANGMUIR_FREE_EVAPORATION
            and isinstance(observation.identity, Identity)
        ):
            candidates.append((experiment, observation))
    assert candidates
    experiment, observation = candidates[0]

    assert not _is_vacuum_fO2_evidence(experiment, observation)
    resolved = _resolved(score_context, observation, experiment)

    assert resolved is not None
    fO2_log = (observation.point_conditions or {}).get("fO2_log")
    assert fO2_log is not None and fO2_log.state.is_value
    assert resolved.route == "observation_fO2_log"
