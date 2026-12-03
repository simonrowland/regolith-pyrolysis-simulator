"""Reader for the fixed reality-test source manifest."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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

# Groups smaller than this can expose an individual independent-source result.
MIN_INDEPENDENT_AGGREGATE_N = 3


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


def exposure_by_source() -> dict[str, str]:
    return {source.source_id: source.exposure_class for source in load_reality_panel()}


def exposure_for_source(
    source_id: str | None, *, exposures: Mapping[str, str] | None = None
) -> str | None:
    panel_exposures = exposure_by_source() if exposures is None else exposures
    return None if not source_id else panel_exposures.get(str(source_id))


def is_independent_source(
    source_id: str | None, *, exposures: Mapping[str, str] | None = None
) -> bool:
    return exposure_for_source(source_id, exposures=exposures) == "independent"


def source_id_for_row(
    row: Mapping[str, Any],
    *,
    observations: Mapping[str, Any] | None = None,
) -> str:
    candidate = row.get("candidate_observation")
    candidate = candidate if isinstance(candidate, Mapping) else {}
    source_id = candidate.get("source_id") or row.get("source_id")
    reference = str(row.get("reference") or row.get("observation_id") or "")
    request = row.get("candidate_request")
    request = request if isinstance(request, Mapping) else {}
    if not reference:
        reference = str(
            request.get("observation_id") or request.get("experiment_id") or ""
        )
    if not reference:
        reference = str(candidate.get("observation_id") or "")
    if not source_id and observations is not None:
        observation = observations.get(reference)
        source_id = None if observation is None else observation.source_id
    if not source_id and "::" in reference:
        source_id = reference.split("::", 1)[0]
    return str(source_id or "")


def is_independent_reference(
    reference: str,
    *,
    observations: Mapping[str, Any] | None = None,
    exposures: Mapping[str, str] | None = None,
) -> bool:
    observation = None if observations is None else observations.get(reference)
    source_id = None if observation is None else observation.source_id
    if not source_id and "::" in reference:
        source_id = reference.split("::", 1)[0]
    return is_independent_source(source_id, exposures=exposures)


def is_independent_row(
    row: Mapping[str, Any],
    *,
    observations: Mapping[str, Any] | None = None,
    exposures: Mapping[str, str] | None = None,
) -> bool:
    source_id = source_id_for_row(row, observations=observations)
    return is_independent_source(source_id, exposures=exposures)


def reality_panel_report_payloads(
    rows: Iterable[Mapping[str, object]],
    *,
    observations: Mapping[str, Any] | None,
    engines: Sequence[Any],
) -> dict[str, object] | None:
    """Build exposure-split aggregates and suppress independent groups below K."""

    from simulator.battery.score import (
        FLAGGED_STRATUM_CATALOGUE_COMPOSITION,
        _engine_from_residual_key,
        _flagged_payload_strata,
        _headline_payload_admits,
        _source_relation_headline_key,
        headline_payloads,
        is_store_stamp_payload,
        refusal_census_payloads,
    )

    manifest = load_reality_panel()
    exposures = {source.source_id: source.exposure_class for source in manifest}
    manifest_counts = {
        exposure_class: sum(
            source.exposure_class == exposure_class for source in manifest
        )
        for exposure_class in ("diagnosis-exposed", "independent")
    }
    class_rows: dict[str, list[Mapping[str, object]]] = {
        exposure_class: [] for exposure_class in manifest_counts
    }
    class_sources: dict[str, set[str]] = {
        exposure_class: set() for exposure_class in manifest_counts
    }

    for row in rows:
        if not isinstance(row, Mapping) or is_store_stamp_payload(row):
            continue
        source_id = source_id_for_row(row, observations=observations)
        exposure_class = exposures.get(source_id)
        if exposure_class is None:
            continue
        class_rows[exposure_class].append(row)
        class_sources[exposure_class].add(source_id)

    if not any(class_rows.values()):
        return None

    headlines: list[dict[str, object]] = []
    classes: dict[str, dict[str, object]] = {}
    for exposure_class, selected in class_rows.items():
        numeric_rows = [
            row for row in selected if isinstance(row.get("numeric"), Mapping)
        ]
        dex_counts: dict[tuple[str, str, str], int] = {}
        if exposure_class == "independent":
            for row in selected:
                numeric = row.get("numeric")
                if (
                    not _headline_payload_admits(row, tier="measured")
                    or not isinstance(numeric, Mapping)
                    or numeric.get("operation") != "dex"
                ):
                    continue
                rail = str(row.get("rail") or "")
                request = row.get("candidate_request")
                request = request if isinstance(request, Mapping) else {}
                engine = str(
                    request.get("engine")
                    or _engine_from_residual_key(row.get("key"))
                )
                relation = _source_relation_headline_key(
                    rail, engine, str(row.get("source_relation") or "")
                )
                group = (rail, engine, relation)
                dex_counts[group] = dex_counts.get(group, 0) + 1
        proxy_numeric = sum(
            not row.get("score_eligible")
            and FLAGGED_STRATUM_CATALOGUE_COMPOSITION
            in _flagged_payload_strata(row)
            for row in numeric_rows
        )
        for headline in headline_payloads(
            selected, engines, observations=observations
        ):
            if not headline.get("n_candidates"):
                continue
            record = {**headline, "exposure_class": exposure_class}
            if exposure_class == "independent":
                group = (
                    str(record.get("rail") or ""),
                    str(record.get("engine") or ""),
                    str(record.get("source_relation") or ""),
                )
                dex_count = dex_counts.get(group, 0)
                _suppress_small_independent_statistics(record, dex_count=dex_count)
            headlines.append(record)
        classes[exposure_class] = {
            "manifest_source_count": manifest_counts[exposure_class],
            "sources_present": len(class_sources[exposure_class]),
            "n_candidates": len(selected),
            "n_refused": sum(
                str(row.get("status") or "") == "refused" for row in selected
            ),
            "n_numeric": len(numeric_rows),
            "n_numeric_but_proxy_stratum": proxy_numeric,
            "refusal_counts": refusal_census_payloads(selected),
        }

    return {
        "panel_id": REALITY_PANEL_ID,
        "classes": classes,
        "headline_rows": headlines,
    }


def _suppress_small_independent_statistics(
    record: dict[str, object], *, dex_count: int
) -> None:
    if int(record.get("n_scored") or 0) < MIN_INDEPENDENT_AGGREGATE_N:
        fields = (
            "n_score_eligible",
            "n_inside_band",
            "n_match",
            "n_banded",
            "n_no_band",
            "match_rate",
            "rms_dex",
            "median_dex",
            "median_abs_dex",
            "band_width_dex",
            "rms_over_band",
            "data_scatter_ratio",
        )
        for field in fields:
            record[field] = None
        record["suppressed"] = f"n<{MIN_INDEPENDENT_AGGREGATE_N}"
        return

    suppressed = False
    if dex_count < MIN_INDEPENDENT_AGGREGATE_N:
        for field in (
            "rms_dex",
            "median_dex",
            "median_abs_dex",
            "band_width_dex",
            "rms_over_band",
            "data_scatter_ratio",
        ):
            record[field] = None
        suppressed = True
    record["band_width_dex"] = None
    record["rms_over_band"] = None
    record["data_scatter_ratio"] = None
    if int(record.get("n_banded") or 0) < MIN_INDEPENDENT_AGGREGATE_N:
        for field in ("n_inside_band", "n_match", "n_banded", "match_rate"):
            record[field] = None
        suppressed = True
    if int(record.get("n_no_band") or 0) < MIN_INDEPENDENT_AGGREGATE_N:
        record["n_no_band"] = None
        suppressed = True
    if suppressed:
        record["suppressed"] = f"n<{MIN_INDEPENDENT_AGGREGATE_N}"
