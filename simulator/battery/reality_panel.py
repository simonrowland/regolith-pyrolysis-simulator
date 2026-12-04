"""Reader for the fixed reality-test source manifest."""

from __future__ import annotations

import hashlib
import io
import json
import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

import yaml


REALITY_PANEL_ID = "reality-panel-v1"
_MANIFEST_PATH = (
    Path(__file__).resolve().parents[2]
    / "data"
    / "battery"
    / "panels"
    / "reality-panel-v1.yaml"
)


def _reality_panel_sidecar_path(output_directory: Path) -> Path:
    return output_directory / "reality-panels.json"


_EXPOSURE_CLASSES = frozenset({"diagnosis-exposed", "independent"})
EXPOSURE_CLASS_ORDER = ("diagnosis-exposed", "independent")

# Groups smaller than this can expose an individual independent-source result.
MIN_INDEPENDENT_AGGREGATE_N = 3

# The committed public JANAF pin entries retain this legacy namespace; do not
# treat other unresolvable `::` segments as source evidence.
_LEGACY_PUBLIC_PIN_PREFIXES = ("janaf::",)

# A new supported row identity must be added to the invariant matrix in
# tests/test_reality_panel_leaderboard.py.
PANEL_IDENTITY_FORMS = (
    "source_id",
    "reference",
    "reference_id",
    "observation_id",
    "experiment_id",
    "candidate_observation.source_id",
    "candidate_observation.observation_id",
    "candidate_observation.experiment_id",
    "candidate_observation.id",
    "candidate_request.observation_id",
    "candidate_request.experiment_id",
    "typed_residual.reference",
    "key",
    "old_key",
    "new_key",
    "alias",
    "comparison_key",
)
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


def _load_reality_panel_observation_catalog(
    root: Path,
) -> dict[str, dict[str, object]]:
    """Load only source observations needed to resolve panel identities."""

    from simulator.battery.migrate import (
        iter_observation_store_paths,
        load_yaml,
        path_matches_source_tokens,
        source_filter_tokens,
    )

    panel_sources = tuple(source.source_id for source in load_reality_panel())
    panel_source_set = frozenset(panel_sources)
    tokens = source_filter_tokens(panel_sources)
    assert tokens is not None
    catalog: dict[str, dict[str, object]] = {}
    found_sources: set[str] = set()
    for directory in (
        root / "data" / "literature" / "extracts-v2",
        root / "data" / "literature" / "observations-v2",
    ):
        for path in iter_observation_store_paths(directory):
            if not path_matches_source_tokens(path, directory, tokens):
                continue
            document = load_yaml(path)
            if not isinstance(document, Mapping):
                continue
            observations = document.get("observations")
            if not isinstance(observations, list):
                continue
            for observation in observations:
                if not isinstance(observation, Mapping):
                    continue
                source_id = observation.get("source_id")
                observation_id = observation.get("observation_id")
                if (
                    not isinstance(source_id, str)
                    or source_id not in panel_source_set
                    or not isinstance(observation_id, str)
                    or not observation_id
                ):
                    continue
                identity = {
                    "source_id": source_id,
                    "observation_id": observation_id,
                    "experiment_id": observation.get("experiment_id"),
                }
                if isinstance(observation.get("id"), str):
                    identity["id"] = observation["id"]
                if isinstance(observation.get("provenance"), Mapping):
                    identity["provenance"] = observation["provenance"]
                catalog[observation_id] = identity
                found_sources.add(source_id)
    missing_sources = panel_source_set - found_sources
    if missing_sources:
        raise ValueError(
            "reality-panel observation catalog is missing sources: "
            + ", ".join(sorted(missing_sources))
        )
    return catalog


def load_reality_panel_report(path: Path) -> dict[str, object] | None:
    """Read a persisted panel aggregate only for the ledger it describes."""

    ledger_path = path.with_name("residuals.jsonl")
    if not path.is_file() or not ledger_path.is_file():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    with ledger_path.open("rb") as ledger:
        return _parse_reality_panel_report_payload(payload, str(path), ledger=ledger)


def load_reality_panel_report_for_rows(
    path: Path,
    rows: Iterable[Mapping[str, object]],
    *,
    observations: Mapping[str, Any] | None = None,
    resolver: _RealityPanelIdentityResolver | None = None,
) -> dict[str, object] | None:
    """Read the single panel decision for these rows and their ledger."""

    return decide_reality_panel(
        rows, observations=observations, resolver=resolver, sidecar_path=path
    )


def _row_payload_counts(rows: Iterable[Mapping[str, object]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        key = json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        counts[key] = counts.get(key, 0) + 1
    return counts


def _omitted_reality_panel(reason: str) -> dict[str, object]:
    if reason not in {"row_filter_active", "partial_run"}:
        raise ValueError(f"unknown reality panel omission reason: {reason!r}")
    return {"panel_id": REALITY_PANEL_ID, "omitted": reason}


def _ledger_row_payload_counts(ledger_bytes: bytes) -> dict[str, int]:
    from simulator.battery.score import is_store_stamp_payload

    rows = []
    for line in ledger_bytes.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if isinstance(row, dict) and not is_store_stamp_payload(row):
            rows.append(row)
    return _row_payload_counts(rows)


def decide_reality_panel(
    rows: Iterable[Mapping[str, object]],
    *,
    observations: Mapping[str, Any] | None = None,
    resolver: _RealityPanelIdentityResolver | None = None,
    comparison_rows: Iterable[Mapping[str, object]] | None = None,
    scope_rows: Iterable[Any] | None = None,
    sidecar_path: Path | None = None,
    sidecar_payload: object | None = None,
    ledger_bytes: bytes | None = None,
    complete_run: bool = False,
    row_filter_active: bool = False,
    partial_run: bool = False,
    engines: Sequence[Any] = (),
) -> dict[str, object] | None:
    """Choose the panel, omission marker, or nothing for one output boundary."""

    rows = tuple(rows)
    identity_resolver = resolver or _build_identity_resolver(
        observations, comparison_rows=comparison_rows
    )
    scope = rows if scope_rows is None else tuple(scope_rows)
    _public_scope, held_out_scope = partition_panel_rows(
        scope, resolver=identity_resolver,
    )
    if complete_run:
        if not held_out_scope:
            return None
        if partial_run:
            return _omitted_reality_panel("partial_run")
        if row_filter_active:
            return _omitted_reality_panel("row_filter_active")
        panel = reality_panel_report_payloads(
            rows, resolver=identity_resolver, engines=engines
        )
        return panel or _omitted_reality_panel("partial_run")

    if sidecar_payload is None and sidecar_path is not None and sidecar_path.is_file():
        sidecar_payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    if ledger_bytes is None and sidecar_path is not None:
        ledger_path = sidecar_path.with_name("residuals.jsonl")
        if ledger_path.is_file():
            ledger_bytes = ledger_path.read_bytes()

    if sidecar_payload is not None and ledger_bytes is not None:
        panel = _parse_reality_panel_report_payload(
            sidecar_payload,
            str(sidecar_path or "reality panel sidecar"),
            ledger=io.BytesIO(ledger_bytes),
        )
        if panel is not None:
            if _row_payload_counts(rows) == _ledger_row_payload_counts(ledger_bytes):
                return panel
            if held_out_scope:
                return _omitted_reality_panel("row_filter_active")
            return None

    return _omitted_reality_panel("partial_run") if held_out_scope else None


def _parse_reality_panel_report_payload(
    payload: object, source: str, *, ledger: BinaryIO
) -> dict[str, object] | None:
    """Validate a decoded panel report against the exact ledger bytes."""

    if not isinstance(payload, dict) or payload.get("panel_id") != REALITY_PANEL_ID:
        raise ValueError(f"invalid persisted {REALITY_PANEL_ID} report: {source}")
    omitted = payload.get("omitted")
    if omitted is None:
        if not isinstance(payload.get("classes"), Mapping) or not isinstance(
            payload.get("headline_rows"), list
        ):
            raise ValueError(
                f"invalid persisted {REALITY_PANEL_ID} report: {source}"
            )
    elif omitted not in {"row_filter_active", "partial_run"}:
        raise ValueError(f"invalid persisted {REALITY_PANEL_ID} report: {source}")
    ledger_sha256 = payload.get("ledger_sha256")
    if (
        not isinstance(ledger_sha256, str)
        or len(ledger_sha256) != 64
        or any(character not in "0123456789abcdef" for character in ledger_sha256)
        or _sha256_stream(ledger) != ledger_sha256
    ):
        return None
    return {key: value for key, value in payload.items() if key != "ledger_sha256"}


def _sha256_stream(stream: BinaryIO) -> str:
    digest = hashlib.sha256()
    while chunk := stream.read(1024 * 1024):
        digest.update(chunk)
    return digest.hexdigest()


def write_reality_panel_report(
    path: Path,
    report: Mapping[str, object] | None,
) -> None:
    """Atomically persist the aggregate panel payload beside its score ledger."""

    _write_reality_panel_report_for_ledger(
        path, report, ledger_path=path.with_name("residuals.jsonl")
    )


def _write_reality_panel_report_for_ledger(
    path: Path,
    report: Mapping[str, object] | None,
    *,
    ledger_path: Path,
) -> None:
    """Stage a report bound to the ledger that will be installed with it."""

    if report is None:
        path.unlink(missing_ok=True)
        path.with_name(path.name + ".partial").unlink(missing_ok=True)
        return
    if report.get("panel_id") != REALITY_PANEL_ID:
        raise ValueError(f"invalid persisted {REALITY_PANEL_ID} report: {path}")
    with ledger_path.open("rb") as ledger:
        bound_report = {**report, "ledger_sha256": _sha256_stream(ledger)}
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    partial.write_text(
        json.dumps(bound_report, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(partial, path)


def _row_identifier_values(row: Any) -> tuple[tuple[str, str], ...]:
    values: list[tuple[str, str]] = []

    def add(form: str, value: Any) -> None:
        if isinstance(value, str) and value:
            values.append((form, value))

    def field(value: Any, name: str) -> Any:
        return value.get(name) if isinstance(value, Mapping) else getattr(value, name, None)

    for form in PANEL_IDENTITY_FORMS:
        if form == "alias":
            aliases = field(row, "aliases") or ()
            if isinstance(aliases, (list, tuple)):
                for alias in aliases:
                    add(form, alias)
            continue
        if form == "typed_residual.reference":
            if type(row).__name__ == "Residual":
                add(form, field(row, "reference"))
            continue
        value = row
        for component in form.split("."):
            value = field(value, component)
            if value is None:
                break
        add(form, value)
    return tuple(dict.fromkeys(values))


def _observation_source_index(
    observations: Mapping[str, Any] | None,
) -> dict[str, tuple[str, ...]]:
    sources_by_identity: dict[str, list[str]] = {}
    if observations is None:
        return {}
    for key, observation in observations.items():
        field = (
            observation.get
            if isinstance(observation, Mapping)
            else lambda name: getattr(observation, name, None)
        )
        source_id = field("source_id")
        if not source_id:
            continue
        observation_id = field("observation_id")
        experiment_id = field("experiment_id")
        identities: list[object] = [
            key,
            observation_id,
            experiment_id,
            field("id"),
        ]
        # Migrations preserve the original ids inside these catalog fields;
        # index the exact originals here instead of parsing output identifiers.
        source_prefix = f"{source_id}::"
        if isinstance(observation_id, str) and observation_id.startswith(source_prefix):
            legacy_observation_id = observation_id[len(source_prefix) :]
            for generated_suffix in ("::T=", "::field:", "::row=", "::h="):
                legacy_observation_id = legacy_observation_id.split(
                    generated_suffix, 1
                )[0]
            if legacy_observation_id:
                identities.append(legacy_observation_id)
        if isinstance(experiment_id, str) and "::experiment::" in experiment_id:
            identities.append(experiment_id.rsplit("::experiment::", 1)[1])
        provenance = field("provenance")
        if isinstance(provenance, Mapping):
            identities.append(provenance.get("duplicate_of_observation_id"))
        for identity in identities:
            if identity:
                sources = sources_by_identity.setdefault(str(identity), [])
                if str(source_id) not in sources:
                    sources.append(str(source_id))
    return {
        identity: tuple(sources)
        for identity, sources in sources_by_identity.items()
    }


class _RealityPanelIdentityResolver:
    def __init__(
        self,
        *,
        observations: Mapping[str, Any],
        comparison_rows: Iterable[Mapping[str, object]] | None = None,
    ) -> None:
        if observations is None:
            raise TypeError("reality-panel identity resolution requires observations")
        self.observations = observations
        self.manifest = load_reality_panel()
        self.exposures = {
            source.source_id: source.exposure_class for source in self.manifest
        }
        # Resolve only prefixes owned by this manifest; arbitrary `::` segments
        # are not source evidence.
        self._qualified_source_prefixes = tuple(
            (f"{source_id}::", source_id) for source_id in self.exposures
        )
        self.observation_sources = _observation_source_index(observations)
        self.comparison_sources: dict[str, tuple[str, ...]] = {}
        from simulator.battery.pins import _pin_comparison_key

        self._pin_comparison_key = _pin_comparison_key
        for comparison in comparison_rows or ():
            source_ids = self.source_ids(comparison, resolve_comparison_keys=False)
            for form, key in _row_identifier_values(comparison):
                if form == "comparison_key":
                    keys = (key, self._pin_comparison_key(key))
                    for comparison_key in keys:
                        if comparison_key:
                            self.comparison_sources[comparison_key] = tuple(
                                dict.fromkeys(
                                    (
                                        *self.comparison_sources.get(
                                            comparison_key, ()
                                        ),
                                        *source_ids,
                                    )
                                )
                            )

    def _sources_for_identifier(self, value: str) -> tuple[str, ...]:
        source_ids = list(self.observation_sources.get(value, ()))
        if value in self.exposures and value not in source_ids:
            source_ids.append(value)
        for prefix, source_id in self._qualified_source_prefixes:
            if value.startswith(prefix) and source_id not in source_ids:
                source_ids.append(source_id)
        return tuple(
            source_id for source_id in source_ids if source_id in self.exposures
        )

    def source_ids(
        self, row: Any, *, resolve_comparison_keys: bool = True
    ) -> tuple[str, ...]:
        sources: list[str] = []
        for form, value in _row_identifier_values(row):
            for source_id in self._sources_for_identifier(value):
                if source_id not in sources:
                    sources.append(source_id)
            if (
                resolve_comparison_keys
                and form
                in {
                    "key",
                    "old_key",
                    "new_key",
                    "alias",
                    "comparison_key",
                }
            ):
                comparison_keys = (value, self._pin_comparison_key(value))
                for comparison_key in comparison_keys:
                    if comparison_key:
                        for related_source in self.comparison_sources.get(
                            comparison_key, ()
                        ):
                            if related_source not in sources:
                                sources.append(related_source)
        return tuple(sources)

    def is_held_out(self, row: Any) -> bool:
        return any(
            self.exposures.get(source_id) == "independent"
            for source_id in self.source_ids(row)
        )

    def source_id(self, row: Any) -> str:
        source_ids = self.source_ids(row)
        return next(
            (
                source_id
                for source_id in source_ids
                if self.exposures.get(source_id) == "independent"
            ),
            source_ids[0] if source_ids else "",
        )

    def has_known_public_source(self, row: Any) -> bool:
        identifiers = _row_identifier_values(row)
        return any(
            source_id not in self.exposures
            for _form, value in identifiers
            for source_id in self.observation_sources.get(value, ())
        ) or any(
            value.startswith(prefix)
            for _form, value in identifiers
            for prefix in _LEGACY_PUBLIC_PIN_PREFIXES
        )


def _build_identity_resolver(
    observations: Mapping[str, Any] | None,
    *,
    comparison_rows: Iterable[Mapping[str, object]] | None = None,
) -> _RealityPanelIdentityResolver:
    if observations is None:
        raise TypeError("reality-panel identity resolution requires observations")
    return _RealityPanelIdentityResolver(
        observations=observations, comparison_rows=comparison_rows
    )


def partition_panel_rows(
    rows: Iterable[Any],
    *,
    observations: Mapping[str, Any] | None = None,
    resolver: _RealityPanelIdentityResolver | None = None,
    comparison_rows: Iterable[Mapping[str, object]] | None = None,
) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    """Split rows once at an output boundary into public and independent rows."""

    identity_resolver = resolver or _build_identity_resolver(
        observations, comparison_rows=comparison_rows
    )
    public_rows: list[Any] = []
    held_out_rows: list[Any] = []
    for row in rows:
        held_out = identity_resolver.is_held_out(row)
        if held_out:
            held_out_rows.append(row)
        else:
            public_rows.append(row)
    return tuple(public_rows), tuple(held_out_rows)


_UNATTRIBUTED_PIN_COUNT_FIELD = "unattributed_unmatched_count"


def partition_pin_failures(
    failures: Iterable[Mapping[str, object]],
    *,
    resolver: _RealityPanelIdentityResolver,
) -> tuple[dict[str, object], ...]:
    """Keep attributable public pin details; count unknown unmatched pins."""

    public_rows, _held_out_rows = partition_panel_rows(failures, resolver=resolver)
    detailed: list[dict[str, object]] = []
    counts_by_reason: dict[str, int] = {}
    for failure in public_rows:
        row = dict(failure)
        preaggregated = row.pop(_UNATTRIBUTED_PIN_COUNT_FIELD, None)
        if preaggregated is not None:
            reason = str(row.get("reason") or "unmatched")
            counts_by_reason[reason] = counts_by_reason.get(reason, 0) + int(
                preaggregated
            )
            continue
        reason = str(row.get("reason") or "unmatched")
        if (
            not resolver.source_ids(row)
            and not resolver.has_known_public_source(row)
        ):
            counts_by_reason[reason] = counts_by_reason.get(reason, 0) + 1
            continue
        detailed.append(row)
    return tuple(detailed) + tuple(
        {
            "reason": reason,
            _UNATTRIBUTED_PIN_COUNT_FIELD: count,
        }
        for reason, count in sorted(counts_by_reason.items())
    )


def public_observations(
    observations: Mapping[str, Any] | None,
    *,
    resolver: _RealityPanelIdentityResolver | None = None,
) -> Mapping[str, Any] | None:
    if observations is None:
        raise TypeError("reality-panel identity resolution requires observations")
    identity_resolver = resolver or _build_identity_resolver(observations)
    public_rows, _held_out_rows = partition_panel_rows(
        observations.values(), resolver=identity_resolver
    )
    public_ids = {id(observation) for observation in public_rows}
    return {
        reference: observation
        for reference, observation in observations.items()
        if id(observation) in public_ids
    }


def reality_panel_report_payloads(
    rows: Iterable[Mapping[str, object]],
    *,
    observations: Mapping[str, Any] | None = None,
    resolver: _RealityPanelIdentityResolver | None = None,
    engines: Sequence[Any],
) -> dict[str, object] | None:
    """Build exposure-split aggregates and suppress independent groups below K."""

    from simulator.battery.score import (
        FLAGGED_STRATUM_CATALOGUE_COMPOSITION,
        _flagged_payload_strata,
        as_decimal,
        _headline_payloads,
        is_store_stamp_payload,
        refusal_census_payloads,
    )

    identity_resolver = resolver or _build_identity_resolver(observations)
    catalog = identity_resolver.observations if observations is None else observations
    manifest = identity_resolver.manifest
    exposures = identity_resolver.exposures
    manifest_counts = {
        exposure_class: sum(
            source.exposure_class == exposure_class for source in manifest
        )
        for exposure_class in EXPOSURE_CLASS_ORDER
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
        source_id = identity_resolver.source_id(row)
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
        numeric_rows: list[Mapping[str, object]] = []
        for row in selected:
            numeric = row.get("numeric")
            if not isinstance(numeric, Mapping):
                continue
            try:
                value = as_decimal(numeric.get("value"))
            except (TypeError, ValueError, ArithmeticError):
                continue
            if not value.is_finite():
                continue
            numeric_rows.append(row)
        proxy_numeric = sum(
            not row.get("score_eligible")
            and FLAGGED_STRATUM_CATALOGUE_COMPOSITION
            in _flagged_payload_strata(row)
            for row in numeric_rows
        )
        for headline in _headline_payloads(
            selected,
            engines,
            observations=catalog,
            include_contributor_counts=True,
        ):
            if not headline.get("n_candidates"):
                continue
            record = {**headline, "exposure_class": exposure_class}
            if exposure_class == "independent":
                for field in ("median_dex", "median_abs_dex"):
                    record.pop(field, None)
                _suppress_small_independent_statistics(record)
            else:
                _remove_contributor_counts(record)
                record.pop("mean_dex", None)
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
    record: dict[str, object],
) -> None:
    threshold = MIN_INDEPENDENT_AGGREGATE_N
    valid_numeric_n = int(record.pop("_n_valid_numeric", 0))
    dex_n = int(record.pop("_n_dex_contributors", 0))
    band_width_n = int(record.pop("_n_band_width_contributors", 0))
    score_eligible_n = int(record.pop("_n_score_eligible_contributors", 0))
    inside_band_n = int(record.pop("_n_inside_band_contributors", 0))
    banded_n = int(record.pop("_n_banded_contributors", 0))
    no_band_n = int(record.pop("_n_no_band_contributors", 0))
    suppressed = False

    if valid_numeric_n < threshold:
        for field in (
            "n",
            "n_scored",
            "n_score_eligible",
            "n_inside_band",
            "n_match",
            "n_banded",
            "n_no_band",
            "match_rate",
            "rms_dex",
            "mean_dex",
            "band_width_dex",
            "rms_over_band",
            "data_scatter_ratio",
        ):
            record[field] = None
        record["suppressed"] = f"n<{threshold}"
        return

    record["n"] = valid_numeric_n
    record["n_scored"] = valid_numeric_n
    if score_eligible_n < threshold:
        record["n_score_eligible"] = None
        suppressed = True
    else:
        record["n_score_eligible"] = score_eligible_n
    if dex_n < threshold:
        for field in ("rms_dex", "mean_dex"):
            record[field] = None
        suppressed = True
    if band_width_n < threshold:
        record["band_width_dex"] = None
        record["rms_over_band"] = None
        record["data_scatter_ratio"] = None
        suppressed = True
    if banded_n < threshold:
        for field in ("n_inside_band", "n_match", "n_banded", "match_rate"):
            record[field] = None
        suppressed = True
    else:
        record["n_inside_band"] = inside_band_n
        record["n_match"] = inside_band_n
        record["n_banded"] = banded_n
        record["match_rate"] = inside_band_n / banded_n
    if no_band_n < threshold:
        record["n_no_band"] = None
        suppressed = True
    else:
        record["n_no_band"] = no_band_n
    if suppressed:
        record["suppressed"] = f"n<{MIN_INDEPENDENT_AGGREGATE_N}"


def _remove_contributor_counts(record: dict[str, object]) -> None:
    for key in tuple(record):
        if key.startswith("_n_"):
            record.pop(key)


def reality_panel_markdown_lines(panel: Mapping[str, object] | None) -> list[str]:
    if panel is None:
        return []
    panel_id = str(panel.get("panel_id") or REALITY_PANEL_ID)
    omitted = panel.get("omitted")
    if omitted is not None:
        return [
            "",
            f"## Reality panel: {panel_id}",
            "",
            f"Panel omitted: {omitted}.",
        ]
    classes = panel.get("classes")
    classes = classes if isinstance(classes, Mapping) else {}
    headline_rows = panel.get("headline_rows")
    headline_rows = headline_rows if isinstance(headline_rows, Sequence) else ()
    lines = [
        "",
        f"## Reality panel: {panel_id}",
        "",
        "Results are split by openimcc exposure class. Independent-source rows are "
        "omitted from ordinary outputs and reported only as aggregates; refused "
        "rows appear as counts by reason.",
    ]
    for exposure_class in EXPOSURE_CLASS_ORDER:
        summary = classes.get(exposure_class)
        summary = summary if isinstance(summary, Mapping) else {}
        refusal_counts = summary.get("refusal_counts")
        refusal_counts = refusal_counts if isinstance(refusal_counts, Mapping) else {}
        lines.extend(
            [
                "",
                f"### {exposure_class}",
                "",
                f"Manifest sources: {summary.get('manifest_source_count', 0)}; "
                f"sources with rows: {summary.get('sources_present', 0)}; "
                f"candidate residuals: {summary.get('n_candidates', 0)}; "
                f"refused: {summary.get('n_refused', 0)}; "
                f"numeric: {summary.get('n_numeric', 0)}; "
                "numeric-but-proxy-stratum: "
                f"{summary.get('n_numeric_but_proxy_stratum', 0)}.",
                "",
                "| rail | engine | candidates | refused | numeric | score eligible | "
                "inside band | banded | RMS dex | mean dex | median abs dex | "
                "RMS/band | no band | match rate | suppression |",
                "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
            ]
        )
        selected = [
            row
            for row in headline_rows
            if isinstance(row, Mapping)
            and row.get("exposure_class") == exposure_class
        ]
        if not selected:
            lines.append(
                "| (none) | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | 0 | — | — |"
            )
        for row in selected:
            rate = row.get("match_rate")
            rate_text = "—" if rate is None else f"{float(rate):.3f}"
            score_eligible = row.get("n_score_eligible")
            score_eligible_text = (
                "—" if score_eligible is None else str(score_eligible)
            )
            suppressed = row.get("suppressed")
            suppression_text = (
                "—" if suppressed is None else f"suppressed: {suppressed}"
            )
            cells = (
                row.get("rail"),
                row.get("engine"),
                row.get("n_candidates", 0),
                row.get("n_refused", 0),
                row.get("n", 0),
                score_eligible_text,
                row.get("n_inside_band"),
                row.get("n_banded"),
                row.get("rms_dex"),
                row.get("mean_dex"),
                row.get("median_abs_dex"),
                row.get("rms_over_band"),
                row.get("n_no_band"),
                rate_text,
                suppression_text,
            )
            lines.append(
                "| " + " | ".join("—" if value is None else str(value) for value in cells) + " |"
            )
        if refusal_counts:
            lines.extend(["", "Refusals by reason:"])
            lines.extend(
                f"- `{reason}`: {count}"
                for reason, count in sorted(refusal_counts.items())
            )
        else:
            lines.extend(["", "Refusals by reason: none."])
    return lines
