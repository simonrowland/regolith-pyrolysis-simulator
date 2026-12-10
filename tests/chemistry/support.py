"""Pytest-independent helpers shared by chemistry tests and data generators."""

from __future__ import annotations

from pathlib import Path

import yaml

from simulator.core import PyrolysisSimulator
from simulator.melt_backend.base import InternalAnalyticalBackend
from simulator.vapour_rail.catalog import vapor_pressure_compatibility_view


DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"


def _load_yaml(name: str) -> dict:
    payload = yaml.safe_load((DATA_DIR / name).read_text())
    if name == "vapor_pressures.yaml":
        # Preserve the schema-v2 catalog payload so sims compile
        # VapourRailCatalog / VapourBatch.
        return vapor_pressure_compatibility_view(payload)
    return payload


def _build_sim(
    feedstock_key: str,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    *,
    additives_kg: dict | None = None,
    builtin_vapor_pressure: bool = True,
) -> PyrolysisSimulator:
    """Build a simulator with a fresh internal-analytical backend."""

    backend = InternalAnalyticalBackend()
    backend.initialize({})
    if builtin_vapor_pressure:
        setpoints_data = dict(setpoints_data)
        kernel_cfg = dict(setpoints_data.get("chemistry_kernel", {}) or {})
        kernel_cfg["allow_fallback_vapor"] = True
        # Chemistry tests opt into the alpha=1.0 prototype for species
        # without measured alpha; production remains fail-loud.
        kernel_cfg["allow_unmeasured_alpha_fallback"] = True
        setpoints_data["chemistry_kernel"] = kernel_cfg
    sim = PyrolysisSimulator(
        backend, setpoints_data, feedstocks_data, vapor_pressure_data
    )
    if builtin_vapor_pressure:
        _force_vaporock_unavailable_for_sim(sim)
    sim.load_batch(feedstock_key, mass_kg=1000.0, additives_kg=additives_kg)
    if builtin_vapor_pressure:
        # load_batch rebuilds the kernel facade, so reapply the override to
        # the provider instance used for subsequent dispatches.
        _force_vaporock_unavailable_for_sim(sim)
    return sim


def _force_vaporock_unavailable_for_sim(sim: PyrolysisSimulator) -> None:
    """Force the registered VapoRock provider's availability probe to fail."""

    from simulator.chemistry.kernel.capabilities import ChemistryIntent

    provider = sim._chem_registry.authoritative_for(ChemistryIntent.VAPOR_PRESSURE)
    if provider is None:
        return

    def _always_unavailable() -> bool:
        return False

    backend = getattr(provider, "_backend", None)
    if backend is not None and hasattr(backend, "is_available"):
        backend.is_available = _always_unavailable  # type: ignore[assignment]
    provider._ensure_backend = lambda: backend  # type: ignore[method-assign]
