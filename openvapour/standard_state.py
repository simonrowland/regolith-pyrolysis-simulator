"""Catalog activity producer and physical reference identities."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any


@dataclass(frozen=True)
class CatalogStandardStateRoles:
    producer_identity: Mapping[str, Any]
    thermodynamic_declaration: Mapping[str, Any]


def catalog_standard_state_roles(
    source_reaction: Mapping[str, Any],
) -> CatalogStandardStateRoles:
    """Return the two deliberately separate catalog standard-state roles.

    ``producer_identity`` is ``activity_input.standard_state``: an exact-match
    handshake against the activity producer's reported identity.  It does not
    declare the reference-reaction physics.  ``thermodynamic_declaration`` is
    ``source_reaction.thermodynamic_standard_state``: the physical standard
    state used by the reaction rail.  Consumers must not substitute one role
    for the other even when most catalog rows happen to make them equal.
    """

    activity_input = source_reaction.get("activity_input")
    producer_identity = (
        activity_input.get("standard_state")
        if isinstance(activity_input, Mapping)
        else None
    )
    thermodynamic_declaration = source_reaction.get(
        "thermodynamic_standard_state"
    )
    return CatalogStandardStateRoles(
        producer_identity=(
            producer_identity
            if isinstance(producer_identity, Mapping)
            else MappingProxyType({})
        ),
        thermodynamic_declaration=(
            thermodynamic_declaration
            if isinstance(thermodynamic_declaration, Mapping)
            else MappingProxyType({})
        ),
    )
