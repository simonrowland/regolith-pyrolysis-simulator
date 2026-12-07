from __future__ import annotations

import json
from collections import Counter, defaultdict

from simulator.battery.enums import MethodToken
from simulator.battery.identity import Identity, quantity_token
from simulator.battery.records import Composition, phase_token
from simulator.battery.score import load_score_context, temperature_of


def _state_summary(state):
    if state is None:
        return {"tag": "absent"}
    if state.is_unknown:
        return {"tag": "unknown", "reason": state.reason}
    if not state.is_value:
        return {"tag": str(state.tag)}
    value = state.value
    if isinstance(value, Composition):
        return {
            "tag": "value",
            "basis": value.amount_basis.value,
            "components": [[key, str(amount)] for key, amount in value.components],
            "proxy_flag": value.proxy_flag,
        }
    return {"tag": "value", "value": str(getattr(value, "value", value))}


def test_d460_static_inputs_probe() -> None:
    target_sources = {
        "inoue-suito-1982-vanadium-mgo-saturated-slag",
        "inoue-suito-1982-na-silicate-sulfur-partitions",
        "iwahashi-2021-cr-oxide-solid-activities",
        "barcza-1979-mn-slag-metal-equilibrium",
        "tsukihashi-1985-na-silicate-mn-p-nitrogen",
    }
    context = load_score_context(sources=tuple(target_sources))
    axes = Counter()
    source_axes = Counter()
    input_axes = Counter()
    examples = defaultdict(list)
    selected = []
    for observation in context.observations.values():
        if observation.source_id not in target_sources:
            continue
        experiment = context.experiments.get(observation.experiment_id)
        if (
            experiment is None
            or not experiment.method.is_value
            or experiment.method.value is not MethodToken.STATIC_EQUILIBRIUM
        ):
            continue
        identity = observation.identity
        if not isinstance(identity, Identity):
            continue
        quantity = quantity_token(identity)
        phase = str(phase_token(identity.species) or "unknown")
        role = (
            "absent"
            if identity.phase_role is None
            else (
                str(identity.phase_role.value.value)
                if identity.phase_role.is_value
                else f"unknown:{identity.phase_role.reason}"
            )
        )
        composition = _state_summary(identity.composition)
        temperature = temperature_of(identity)
        key = (
            observation.source_id,
            "unknown" if quantity is None else quantity.value,
            phase,
            role,
            observation.value.kind.value,
        )
        axes[key[1:]] += 1
        source_axes[key] += 1
        input_axes[(key[1], key[2], key[3], composition["tag"], temperature is not None)] += 1
        if len(examples[key]) < 2:
            examples[key].append(
                {
                    "observation_id": observation.observation_id,
                    "value": observation.value.kind.value,
                    "point": None if observation.value.point is None else str(observation.value.point),
                    "locator": None if observation.locator is None else {
                        "page": observation.locator.page,
                        "published_page": observation.locator.published_page,
                        "table": observation.locator.table,
                        "note": observation.locator.note,
                        "record": observation.locator.record,
                        "equation": observation.locator.equation,
                    },
                    "composition": composition,
                    "fO2_Pa": _state_summary(identity.fO2_Pa),
                    "total_pressure_Pa": _state_summary(identity.total_pressure_Pa),
                    "temperature_K": None if temperature is None else str(temperature),
                    "reference_state": _state_summary(identity.reference_state),
                }
            )
        selected.append(observation.observation_id)

    print(
        "D460_STATIC_INPUTS="
        + json.dumps(
            {
                "target_source_static_observations": len(selected),
                "quantity_phase_role_value_kind": [
                    {"key": list(key), "count": count}
                    for key, count in sorted(axes.items())
                ],
                "source_quantity_phase_role_value_kind": [
                    {"key": list(key), "count": count}
                    for key, count in sorted(source_axes.items())
                ],
                "composition_temperature_availability": [
                    {"key": list(key), "count": count}
                    for key, count in sorted(input_axes.items())
                ],
                "examples": [
                    {"key": list(key), "examples": values}
                    for key, values in sorted(examples.items())
                ],
            },
            sort_keys=True,
        )
    )
    target_axes = {
        ("inoue-suito-1982-vanadium-mgo-saturated-slag", "equilibrium_phase_composition", "l", "metal", "point"),
        ("inoue-suito-1982-vanadium-mgo-saturated-slag", "equilibrium_phase_composition", "l", "slag", "point"),
        ("inoue-suito-1982-na-silicate-sulfur-partitions", "equilibrium_phase_composition", "l", "metal", "point"),
        ("inoue-suito-1982-na-silicate-sulfur-partitions", "equilibrium_phase_composition", "l", "slag", "point"),
        ("iwahashi-2021-cr-oxide-solid-activities", "activity", "cr", "absent", "point"),
        ("iwahashi-2021-cr-oxide-solid-activities", "activity_coefficient", "l", "metal", "point"),
        ("barcza-1979-mn-slag-metal-equilibrium", "activity", "l", "metal", "point"),
        ("tsukihashi-1985-na-silicate-mn-p-nitrogen", "distribution_ratio", "l", "slag", "point"),
    }
    assert len(selected) == 795
    assert sum(source_axes[(source, *axis)] for source, *axis in target_axes) == 770
