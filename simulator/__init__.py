"""Oxygen Shuttle regolith pyrolysis simulator engine."""

from . import _blas_policy

_blas_policy.prepare()

# Preserve the startup pool snapshot without importing core and its melt
# engines when only a chemistry leaf is requested.
import numpy as _numpy  # noqa: E402,F401

_blas_policy.finish()

__all__ = (
    "PyrolysisSimulator",
    "MeltState",
    "CampaignPhase",
    "DecisionType",
    "HourSnapshot",
    "BatchRecord",
    "CondensationTrain",
    "EvaporationFlux",
    "ProcessInventory",
    "OXIDE_SPECIES",
    "METAL_SPECIES",
)


def __getattr__(name: str) -> object:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from simulator import core

    value = getattr(core, name)
    globals()[name] = value
    return value
