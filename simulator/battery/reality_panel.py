"""Reader for the fixed reality-test source manifest."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml


REALITY_PANEL_ID = "reality-panel-v1"
_MANIFEST_PATH = (
    Path(__file__).resolve().parents[2]
    / "data"
    / "battery"
    / "panels"
    / "reality-panel-v1.yaml"
)
_EXPOSURE_CLASSES = frozenset({"diagnosis-exposed", "independent"})


@dataclass(frozen=True)
class RealityPanelSource:
    source_id: str
    exposure_class: str
    basis: str


def load_reality_panel() -> tuple[RealityPanelSource, ...]:
    """Load and validate the scored source list and its exposure labels."""

    payload = yaml.safe_load(_MANIFEST_PATH.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("panel_id") != REALITY_PANEL_ID:
        raise ValueError(f"invalid {REALITY_PANEL_ID} manifest")
    raw_sources = payload.get("sources")
    if not isinstance(raw_sources, list):
        raise ValueError(f"{REALITY_PANEL_ID} manifest sources must be a list")

    sources: list[RealityPanelSource] = []
    seen: set[str] = set()
    for raw in raw_sources:
        if not isinstance(raw, dict):
            raise ValueError(f"{REALITY_PANEL_ID} manifest source must be a mapping")
        source_id = raw.get("source_id")
        exposure_class = raw.get("openimcc_exposure")
        basis = raw.get("basis")
        if not isinstance(source_id, str) or not source_id.strip():
            raise ValueError(f"{REALITY_PANEL_ID} manifest source_id is required")
        source_id = source_id.strip()
        if source_id in seen:
            raise ValueError(f"duplicate {REALITY_PANEL_ID} source {source_id!r}")
        if (
            not isinstance(exposure_class, str)
            or exposure_class not in _EXPOSURE_CLASSES
        ):
            raise ValueError(
                f"invalid openimcc exposure class for {source_id!r}: "
                f"{exposure_class!r}"
            )
        if not isinstance(basis, str) or not basis.strip():
            raise ValueError(f"{REALITY_PANEL_ID} source {source_id!r} needs a basis")
        seen.add(source_id)
        sources.append(
            RealityPanelSource(source_id, exposure_class, basis.strip())
        )
    return tuple(sources)
