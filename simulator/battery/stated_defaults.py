"""Apply typed scoring-time defaults to residual identity comparisons."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from simulator.battery.enums import NoticeKind, Phase
from simulator.battery.identity import Identity
from simulator.battery.records import Notice, State, phase_token


def identity_with_stated_phase_default(
    identity: Identity | None,
    notices: Sequence[Notice],
) -> Identity | None:
    """Apply the persisted phase decision to an unresolved identity copy."""

    if identity is None or identity.species is None:
        return identity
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
    if default is None or phase_token(identity.species) is not None:
        return identity
    try:
        assumed_phase = Phase(default.assumed_value)
    except ValueError:
        return identity
    return replace(
        identity,
        species=replace(identity.species, phase=State.of(assumed_phase)),
    )
