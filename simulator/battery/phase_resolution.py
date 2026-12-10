"""Apply persisted thermochemistry phase decisions to identity comparisons."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from simulator.battery.enums import NoticeKind, Phase
from simulator.battery.identity import Identity
from simulator.battery.records import Notice, State, phase_token

SOURCE_PHASE_BINDING_PREFIX = "source-phase-window:"


def identity_with_phase_decision(
    identity: Identity | None,
    candidate_identity: Identity | None,
    notices: Sequence[Notice],
) -> Identity | None:
    """Apply a persisted source phase binding or typed default to a copy."""

    if identity is None or identity.species is None:
        return identity
    if phase_token(identity.species) is not None:
        return identity
    candidate_phase = (
        None
        if candidate_identity is None or candidate_identity.species is None
        else candidate_identity.species.phase
    )
    if (
        isinstance(candidate_phase, State)
        and candidate_phase.is_value
        and candidate_phase.reason is not None
        and candidate_phase.reason.startswith(SOURCE_PHASE_BINDING_PREFIX)
        and isinstance(candidate_phase.value, Phase)
    ):
        return replace(
            identity,
            species=replace(identity.species, phase=candidate_phase),
        )
    default = next(
        (
            notice.stated_default
            for notice in notices
            if notice.kind is NoticeKind.STATED_DEFAULT
            and notice.stated_default is not None
            and notice.stated_default.axis == "phase"
        ),
        None,
    )
    if default is None:
        return identity
    try:
        assumed_phase = Phase(default.assumed_value)
    except ValueError:
        return identity
    return replace(
        identity,
        species=replace(identity.species, phase=State.of(assumed_phase)),
    )
