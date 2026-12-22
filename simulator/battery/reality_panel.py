"""Reader for the fixed reality-test source manifest."""

from __future__ import annotations

import hashlib
import io
import json
import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Any, BinaryIO

import yaml

from simulator.battery.pins import _UNATTRIBUTED_PIN_COUNT_FIELD


REALITY_PANEL_ID = "reality-panel-v1"
PANEL_WITHHOLD_HELD_OUT = "reality-panel-held-out"
PANEL_WITHHOLD_UNRESOLVABLE = "reality-panel-unresolvable"


def panel_withhold_reason(source_class: str) -> str | None:
    """Typed reason for a row the public residual body must not carry.

    The record names the class and, through ``panel_withheld_records``,
    the count. It does not name the observation.
    """

    if source_class == "held-out":
        return PANEL_WITHHOLD_HELD_OUT
    if source_class == "unresolvable":
        return PANEL_WITHHOLD_UNRESOLVABLE
    return None


def record_panel_withhold(counts: dict[str, int], source_class: str) -> str:
    """Count one withheld row. A public class is a caller bug, not a drop."""

    reason = panel_withhold_reason(source_class)
    if reason is None:
        raise ValueError(f"panel row is not withheld: {source_class!r}")
    counts[reason] = counts.get(reason, 0) + 1
    return reason


def panel_withheld_records(
    counts: Mapping[str, int],
) -> list[dict[str, object]]:
    """Stamp and census shape: reason and count, sorted, ids discarded."""

    return [
        {"reason": str(reason), "count": int(count)}
        for reason, count in sorted(counts.items())
        if int(count) > 0
    ]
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

# A new supported row identity must be added to the invariant matrix in
# tests/test_reality_panel_leaderboard.py.
PANEL_IDENTITY_FORMS = (
    "source_id",
    "reference",
    "reference_id",
    "observation_id",
    "candidate",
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
    *,
    sources: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Load observations for the requested reality-panel source set."""

    from simulator.battery.migrate import (
        _load_migrated_observations,
        source_filter_tokens,
    )

    panel_sources = tuple(source.source_id for source in load_reality_panel())
    requested_sources = panel_sources if sources is None else sources
    catalog = _load_migrated_observations(
        root, source_filter_tokens(sources)
    )
    found_sources = {
        getattr(observation, "source_id", None) for observation in catalog.values()
    }
    missing_sources = set(requested_sources) - found_sources
    if missing_sources:
        count = len(missing_sources)
        noun = "source" if count == 1 else "sources"
        raise ValueError(
            f"reality-panel observation catalog is missing {count} panel {noun}"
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
    catalog: Mapping[str, Any] | None = None,
    resolver: _RealityPanelIdentityResolver | None = None,
) -> dict[str, object] | None:
    """Read the single panel decision for these rows and their ledger."""

    return decide_reality_panel(
        rows,
        observations=observations,
        catalog=catalog,
        resolver=resolver,
        sidecar_path=path,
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
    catalog: Mapping[str, Any] | None = None,
    identity_index: Mapping[str, tuple[str, ...]] | None = None,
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
        observations,
        comparison_rows=comparison_rows,
        identity_index=_resolver_index(
            observations, catalog=catalog, identity_index=identity_index
        ),
    )
    scope = rows if scope_rows is None else tuple(scope_rows)
    _public_scope, held_out_scope = partition_panel_rows(
        scope,
        resolver=identity_resolver,
        catalog=catalog,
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


def _is_residual_identity_row(row: Any) -> bool:
    if type(row).__name__ == "Residual":
        return True
    return isinstance(row, Mapping) and "reference" in row and any(
        field in row
        for field in ("candidate_observation", "numeric", "score_eligible", "execution")
    )


def _is_count_only_panel_row(row: Any) -> bool:
    return (
        isinstance(row, Mapping)
        and set(row) == {"reason", _UNATTRIBUTED_PIN_COUNT_FIELD}
        and isinstance(row.get("reason"), str)
        and type(row.get(_UNATTRIBUTED_PIN_COUNT_FIELD)) is int
        and row[_UNATTRIBUTED_PIN_COUNT_FIELD] > 0
    )


def _normalized_identity_values(value: str) -> tuple[str, ...]:
    """Return catalog lookup forms for one row, pin, or alias identity."""

    from simulator.battery.compilation_tier import parent_observation_id

    if "::" not in value and ":T=" not in value and not value.startswith(
        "engine:"
    ):
        # A series cell id is ``parent#t<T>v<value>``. The catalog stores the
        # parent. Leaving the parent out makes the reference unresolvable and
        # the residual writer drops the row.
        parent = parent_observation_id(value)
        if parent != value:
            return (value, parent)
        return (value,)

    from simulator.battery.pins import _pin_reference_identities

    normalized: list[str] = []
    for identity in _pin_reference_identities(value):
        if identity not in normalized:
            normalized.append(identity)
        parent = parent_observation_id(identity)
        if parent not in normalized:
            normalized.append(parent)
    return tuple(normalized)


def _evidence_root(
    observations: Mapping[str, Any] | None,
    *,
    catalog: Mapping[str, Any] | None = None,
    root: Path | None = None,
    identity_index: Mapping[str, tuple[str, ...]] | None = None,
) -> Path | None:
    """Keep unrooted indexes neutral until the resolver needs evidence."""

    data_root = (
        getattr(observations, "root", None)
        or getattr(catalog, "root", None)
        or getattr(identity_index, "root", None)
    )
    if data_root is not None and root is not None and data_root.resolve() != root.resolve():
        raise ValueError(f"Explicit root {root} conflicts with evidence root {data_root}")
    return data_root or root


class _ObservationSourceIndex(dict[str, tuple[str, ...]]):
    """Normalized source lookup with the raw catalog identities beside it."""

    def __init__(
        self,
        normalized: Mapping[str, tuple[str, ...]],
        exact: Mapping[str, tuple[str, ...]],
        root: Path | None,
    ) -> None:
        super().__init__(normalized)
        self.exact = exact
        self.root = root


def _observation_source_index(
    observations: Mapping[str, Any] | None,
    *,
    root: Path | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> _ObservationSourceIndex:
    """Index stored identities and their supported stable-id interpretations."""

    exact_sources: dict[str, list[str]] = {}
    sources_by_identity: dict[str, list[str]] = {}
    if observations is not None:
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
            locator = field("locator")
            locator_record = (
                locator.get("record")
                if isinstance(locator, Mapping)
                else getattr(locator, "record", None)
            )
            identities: list[object] = [
                key,
                source_id,
                observation_id,
                experiment_id,
                (
                    experiment_id.partition("::experiment::")[0]
                    if isinstance(experiment_id, str)
                    else None
                ),
                field("id"),
                locator_record,
            ]
            if (
                isinstance(experiment_id, str)
                and "::experiment::" in experiment_id
            ):
                identities.append(experiment_id.rsplit("::experiment::", 1)[1])
            provenance = field("provenance")
            if isinstance(provenance, Mapping):
                identities.append(provenance.get("duplicate_of_observation_id"))
            for raw_identity in identities:
                if not raw_identity:
                    continue
                identity = str(raw_identity)
                exact = exact_sources.setdefault(identity, [])
                if str(source_id) not in exact:
                    exact.append(str(source_id))
                for normalized in _normalized_identity_values(identity):
                    sources = sources_by_identity.setdefault(normalized, [])
                    if str(source_id) not in sources:
                        sources.append(str(source_id))

    from simulator.battery.migrate import load_aliases

    for alias, work_id in load_aliases().items():
        work_sources = exact_sources.get(work_id, ()) or sources_by_identity.get(
            work_id, ()
        )
        if not work_sources:
            for normalized in _normalized_identity_values(work_id):
                work_sources = exact_sources.get(normalized, ()) or sources_by_identity.get(
                    normalized, ()
                )
                if work_sources:
                    break
        exact = exact_sources.setdefault(alias, [])
        for source_id in work_sources:
            if source_id not in exact:
                exact.append(source_id)
        for normalized in _normalized_identity_values(alias):
            sources = sources_by_identity.setdefault(normalized, [])
            for source_id in work_sources:
                if source_id not in sources:
                    sources.append(source_id)

    exact_index = {
        identity: tuple(sources) for identity, sources in exact_sources.items()
    }
    normalized_index = {
        identity: tuple(sources) for identity, sources in sources_by_identity.items()
    }
    return _ObservationSourceIndex(
        normalized_index, exact_index, _evidence_root(observations, catalog=catalog, root=root)
    )


def _reality_panel_identity_input_signature(
    root: Path,
    *,
    comparison_path: Path | None = None,
) -> tuple[tuple[str, int | None, int | None], ...]:
    """Identify the store and sidecars read by the identity loaders."""

    from simulator.battery.migrate import ALIASES_PATH, iter_observation_store_paths

    literature = root / "data" / "literature"
    paths = [
        path
        for directory in (
            literature / "extracts-v2",
            literature / "observations-v2",
        )
        for path in iter_observation_store_paths(directory)
    ]
    paths.extend((ALIASES_PATH, _MANIFEST_PATH))
    paths.append(root / "data" / "vapour_rail_validation_pins.yaml")
    if comparison_path is not None:
        paths.append(comparison_path)
    signature: list[tuple[str, int | None, int | None]] = []
    for path in sorted(set(paths), key=str):
        try:
            stat = path.stat()
        except FileNotFoundError:
            signature.append((str(path), None, None))
        else:
            signature.append((str(path), stat.st_size, stat.st_mtime_ns))
    return tuple(signature)


def _independent_identity_registry(
    comparison_rows: Iterable[Mapping[str, object]] | None = None,
) -> frozenset[str]:
    from simulator.battery.migrate import REPO_ROOT
    from simulator.battery.compilation_tier import (
        _load_battery_compilation_comparisons,
    )

    workspace_comparisons = comparison_rows is None
    if workspace_comparisons:
        rows = _load_battery_compilation_comparisons(
            REPO_ROOT / "data" / "battery"
        )
    else:
        rows = tuple(comparison_rows)
    comparison_identities = tuple(
        (reference, tuple(_row_identifier_values(row)))
        for row in rows
        if isinstance(
            reference := row.get("reference_id") or row.get("reference"), str
        )
    )
    return _cached_independent_identity_registry(
        REPO_ROOT,
        _reality_panel_identity_input_signature(
            REPO_ROOT,
            comparison_path=(
                REPO_ROOT / "data" / "battery" / "compilation-comparisons.jsonl"
                if workspace_comparisons
                else None
            ),
        ),
        comparison_identities,
    )


@lru_cache(maxsize=2)
def _cached_independent_identity_registry(
    root: Path,
    _input_signature: tuple[tuple[str, int | None, int | None], ...],
    comparison_identities: tuple[
        tuple[str, tuple[tuple[str, str], ...]], ...
    ],
) -> frozenset[str]:
    """Resolve and cache every committed identity that names an independent source."""

    from simulator.battery.migrate import load_aliases

    panel_sources = load_reality_panel()
    independent_sources = {
        source.source_id
        for source in panel_sources
        if source.exposure_class == "independent"
    }
    _observations, identity_index = _load_reality_panel_observation_index(
        root, sources=tuple(sorted(independent_sources))
    )
    identities: set[str] = set()

    def add(identity: object) -> None:
        if not isinstance(identity, str) or not identity:
            return
        identities.add(identity)
        identities.update(_normalized_identity_values(identity))

    for source_id in independent_sources:
        add(source_id)

    def is_independent_identity(identity: str) -> bool:
        if identity in identities:
            return True
        exact_sources = identity_index.get(identity, ())
        if exact_sources:
            return bool(independent_sources.intersection(exact_sources))
        return any(
            normalized in identities
            or independent_sources.intersection(identity_index.get(normalized, ()))
            for normalized in _normalized_identity_values(identity)
        )

    for identity, source_ids in identity_index.items():
        if independent_sources.intersection(source_ids):
            add(identity)

    for reference, identifier_values in comparison_identities:
        if not is_independent_identity(reference):
            continue
        for _form, value in identifier_values:
            add(value)

    for alias, work_id in load_aliases().items():
        if is_independent_identity(work_id):
            add(alias)

    return frozenset(identities)


def _load_reality_panel_observation_index(
    root: Path,
    sources: tuple[str, ...] | None = None,
) -> tuple[dict[str, Any], dict[str, tuple[str, ...]]]:
    signature = _reality_panel_identity_input_signature(root)
    return _cached_reality_panel_observation_index(root, sources, signature)


@lru_cache(maxsize=2)
def _cached_reality_panel_observation_index(
    root: Path,
    sources: tuple[str, ...] | None,
    _input_signature: tuple[tuple[str, int | None, int | None], ...],
) -> tuple[dict[str, Any], dict[str, tuple[str, ...]]]:
    """Load and index one immutable catalog snapshot per process and selection."""

    observations = _load_reality_panel_observation_catalog(root, sources=sources)
    return observations, _observation_source_index(observations, root=root)


_independent_identity_registry.cache_clear = (
    _cached_independent_identity_registry.cache_clear
)
_load_reality_panel_observation_index.cache_clear = (
    _cached_reality_panel_observation_index.cache_clear
)


@dataclass(frozen=True)
class _IdentityResolution:
    source_class: str
    source_ids: tuple[str, ...]
    source_id: str


class _RealityPanelIdentityResolver:
    def __init__(
        self,
        *,
        observations: Mapping[str, Any],
        comparison_rows: Iterable[Mapping[str, object]] | None = None,
        identity_index: Mapping[str, tuple[str, ...]],
        registry_check: bool = True,
    ) -> None:
        if observations is None:
            raise TypeError("reality-panel identity resolution requires observations")
        resolved_comparison_rows = (
            None if comparison_rows is None else tuple(comparison_rows)
        )
        self.observations = observations
        self.manifest = load_reality_panel()
        self.exposures = {
            source.source_id: source.exposure_class for source in self.manifest
        }
        self.independent_identities = (
            (
                _independent_identity_registry()
                if resolved_comparison_rows is None
                else _independent_identity_registry(resolved_comparison_rows)
            )
            if registry_check
            else frozenset()
        )
        self.observation_sources = _resolver_index(
            observations, identity_index=identity_index
        )
        self.exact_observation_sources = self.observation_sources.exact
        self.comparison_sources: dict[str, _IdentityResolution] = {}
        for comparison in resolved_comparison_rows or ():
            resolution = self.resolve(
                comparison,
                comparison_links=False,
                registry_check=registry_check,
            )
            for form, key in _row_identifier_values(comparison):
                if form == "comparison_key":
                    for identity in dict.fromkeys(
                        (key, *_normalized_identity_values(key))
                    ):
                        existing = self.comparison_sources.get(identity)
                        if existing is None:
                            self.comparison_sources[identity] = resolution
                            continue
                        source_ids = tuple(
                            dict.fromkeys(
                                (*existing.source_ids, *resolution.source_ids)
                            )
                        )
                        held_out = next(
                            (
                                item
                                for item in (existing, resolution)
                                if item.source_class == "held-out"
                            ),
                            None,
                        )
                        source_class = (
                            "held-out"
                            if held_out is not None
                            else "public"
                            if source_ids
                            else "unresolvable"
                        )
                        self.comparison_sources[identity] = _IdentityResolution(
                            source_class,
                            source_ids,
                            (held_out.source_id if held_out is not None else "")
                            or existing.source_id
                            or resolution.source_id,
                        )

    @cached_property
    def _vapour_aliases(self) -> dict[str, dict[str, str]]:
        from simulator.battery.migrate import REPO_ROOT, load_yaml
        from simulator.battery.pins import _vapour_pin_identities

        root = self.observation_sources.root or REPO_ROOT
        evidence = root / "data" / "vapour_rail_validation_pins.yaml"
        if not evidence.is_file():
            return {}

        # Only bind aliases backed by the pin evidence. A supplied alias alone
        # must never make an unrelated synthetic key public.
        aliases = {}
        for species, body in load_yaml(evidence).get("species", {}).items():
            for channel, validation in body.get("validations", {}).items():
                if "pinned_residual_dex" not in validation:
                    continue
                old_key, key, sources = _vapour_pin_identities(species, channel, validation)
                for alias, source in sources.items():
                    aliases[alias] = dict.fromkeys((alias, old_key, key), source)
        return aliases

    def _matching_sources(
        self,
        identity: str,
        *,
        comparison_links: bool,
        registry_check: bool,
        normalized_lookup: bool = False,
    ) -> tuple[tuple[str, ...], bool, _IdentityResolution | None]:
        sources = list(self.exact_observation_sources.get(identity, ()))
        registry_hit = registry_check and identity in self.independent_identities
        if not sources and (normalized_lookup or registry_hit):
            sources = list(self.observation_sources.get(identity, ()))
        comparison_resolution = None
        if comparison_links:
            comparison_resolution = self.comparison_sources.get(identity)
            if comparison_resolution is not None:
                sources.extend(comparison_resolution.source_ids)
        return (
            tuple(dict.fromkeys(sources)),
            registry_hit,
            comparison_resolution,
        )

    def resolve(
        self,
        row: Any,
        *,
        matched_row: Any | None = None,
        comparison_links: bool = True,
        registry_check: bool = True,
    ) -> _IdentityResolution:
        if _is_count_only_panel_row(row):
            return _IdentityResolution("public", (), "")
        if _is_residual_identity_row(row):
            matched_row = None
        prepared: list[tuple[Any, list[tuple[Any, ...]]]] = []
        interpreted_sources: list[str] = []
        comparison_source_id = ""
        held_out = False
        rows = (row,) if matched_row is None else (row, matched_row)
        for candidate in rows:
            values = _row_identifier_values(candidate)
            evidence_sources = {}
            for form, alias in values:
                if form == "alias" and "::vapour_rail_validation_pins::" in alias:
                    evidence_sources.update(self._vapour_aliases.get(alias, {}))
            comparison_row = (
                isinstance(candidate, Mapping)
                and "reference_id" in candidate
                and "comparison_channel" in candidate
            )
            if comparison_row:
                values = tuple(
                    sorted(values, key=lambda item: item[0] != "comparison_key")
                )
            interpretations_for_candidate: list[tuple[Any, ...]] = []
            for form, value in values:
                (
                    exact_sources,
                    exact_registry_hit,
                    exact_comparison,
                ) = self._matching_sources(
                    value,
                    comparison_links=comparison_links,
                    registry_check=registry_check,
                )
                exact_comparison_match = (
                    exact_comparison is not None
                    and exact_comparison.source_class != "unresolvable"
                )
                identity_matches: list[tuple[str, tuple[str, ...], Any]] = []
                identities = (value, *_normalized_identity_values(value))
                if value in evidence_sources:
                    identities += (evidence_sources[value],)
                for identity in dict.fromkeys(identities):
                    if identity == value and (
                        exact_sources or exact_registry_hit or exact_comparison_match
                    ):
                        identity_sources = exact_sources
                        registry_hit = exact_registry_hit
                        comparison_resolution = exact_comparison
                    else:
                        (
                            identity_sources,
                            registry_hit,
                            comparison_resolution,
                        ) = self._matching_sources(
                            identity,
                            comparison_links=comparison_links,
                            registry_check=registry_check,
                            normalized_lookup=True,
                        )
                    identity_match = (
                        identity,
                        identity_sources,
                        comparison_resolution,
                    )
                    identity_matches.append(identity_match)
                    held_out_identity_sources = tuple(
                        dict.fromkeys(
                            (
                                *identity_sources,
                                *self.observation_sources.get(identity, ()),
                            )
                        )
                    )
                    for source_id in held_out_identity_sources:
                        if source_id not in interpreted_sources:
                            interpreted_sources.append(source_id)
                    identity_held_out = (
                        registry_hit
                        or (
                            comparison_resolution is not None
                            and comparison_resolution.source_class == "held-out"
                        )
                        or any(
                            self.exposures.get(source_id) == "independent"
                            for source_id in held_out_identity_sources
                        )
                    )
                    direct_independent_source = (
                        form
                        in {"source_id", "candidate_observation.source_id"}
                        and self.exposures.get(value) == "independent"
                    )
                    if identity_held_out or direct_independent_source:
                        held_out = True
                        if (
                            direct_independent_source
                            and value not in interpreted_sources
                        ):
                            interpreted_sources.append(value)
                        if (
                            comparison_resolution is not None
                            and comparison_resolution.source_class == "held-out"
                        ):
                            comparison_source_id = (
                                comparison_source_id
                                or comparison_resolution.source_id
                            )
                interpretations_for_candidate.append(
                    (
                        form,
                        value,
                        exact_sources,
                        exact_comparison,
                        bool(exact_sources or exact_comparison_match),
                        identity_matches,
                    )
                )
            prepared.append((candidate, interpretations_for_candidate))

        if held_out:
            independent_sources = tuple(
                source_id
                for source_id in interpreted_sources
                if self.exposures.get(source_id) == "independent"
            )
            source_ids = independent_sources + tuple(
                source_id
                for source_id in interpreted_sources
                if self.exposures.get(source_id) != "independent"
            )
            return _IdentityResolution(
                "held-out",
                source_ids,
                (
                    independent_sources[0]
                    if independent_sources
                    else comparison_source_id
                ),
            )

        sources: list[str] = []
        unresolved = False
        for candidate, interpretations_for_candidate in prepared:
            comparison_row = (
                isinstance(candidate, Mapping)
                and "reference_id" in candidate
                and "comparison_channel" in candidate
            )
            if not interpretations_for_candidate:
                unresolved = True
            comparison_key_resolved = False
            primary_reference_resolved = False
            for (
                form,
                value,
                exact_sources,
                exact_comparison,
                exact_identity_resolved,
                identity_matches,
            ) in interpretations_for_candidate:
                normalized_matches = [
                    match
                    for match in identity_matches
                    if match[1]
                ]
                matches = (
                    [(value, exact_sources, exact_comparison)]
                    if exact_identity_resolved
                    else normalized_matches
                )
                if not exact_identity_resolved:
                    exact_catalog_ids = {
                        identity
                        for identity, _, comparison in matches
                        if self.exact_observation_sources.get(identity)
                        or (
                            comparison is not None
                            and comparison.source_class != "unresolvable"
                        )
                    }
                    if exact_catalog_ids:
                        matches = [
                            match for match in matches if match[0] in exact_catalog_ids
                        ]

                resolved_sources: list[str] = []
                for _identity, identity_sources, _comparison_resolution in matches:
                    for source_id in identity_sources:
                        if source_id not in resolved_sources:
                            resolved_sources.append(source_id)
                if form == "comparison_key" and resolved_sources:
                    comparison_key_resolved = True
                if form in {
                    "reference",
                    "reference_id",
                    "typed_residual.reference",
                } and resolved_sources:
                    primary_reference_resolved = True
                if not resolved_sources:
                    if comparison_row and form == "comparison_key":
                        continue
                    if (
                        comparison_row
                        and form == "reference_id"
                        and comparison_key_resolved
                    ):
                        # The sidecar key identifies the row when its
                        # producer's reference label is not a catalog identity.
                        continue
                    # A scorer candidate may be absent from the measured
                    # catalog, while an unresolved candidate alone cannot
                    # replace an independently resolved primary reference.
                    if form != "candidate" and not (
                        primary_reference_resolved
                        and form.startswith("candidate_observation.")
                    ):
                        unresolved = True
                for source_id in resolved_sources:
                    if source_id not in sources:
                        sources.append(source_id)
        source_class = (
            "public"
            if sources and not unresolved
            else "unresolvable"
        )
        return _IdentityResolution(
            source_class,
            tuple(sources),
            sources[0] if sources else "",
        )

    def _source_ids(
        self,
        row: Any,
        *,
        matched_row: Any | None = None,
        comparison_links: bool = True,
        registry_check: bool = True,
    ) -> tuple[str, ...]:
        return self.resolve(
            row,
            matched_row=matched_row,
            comparison_links=comparison_links,
            registry_check=registry_check,
        ).source_ids

    def source_ids(
        self,
        row: Any,
        *,
        matched_row: Any | None = None,
    ) -> tuple[str, ...]:
        return self.resolve(row, matched_row=matched_row).source_ids

    def is_held_out(self, row: Any, *, matched_row: Any | None = None) -> bool:
        return self.resolve(row, matched_row=matched_row).source_class == "held-out"

    def is_public(self, row: Any, *, matched_row: Any | None = None) -> bool:
        return self.source_class(row, matched_row=matched_row) == "public"

    def source_class(self, row: Any, *, matched_row: Any | None = None) -> str:
        return self.resolve(row, matched_row=matched_row).source_class

    def source_id(self, row: Any, *, matched_row: Any | None = None) -> str:
        return self.resolve(row, matched_row=matched_row).source_id


@dataclass(frozen=True)
class _RealityPanelIdentityInputs:
    observations: Mapping[str, Any]
    catalog: Mapping[str, Any] | None
    comparison_rows: tuple[Mapping[str, object], ...]
    identity_index: Mapping[str, tuple[str, ...]]
    resolver: _RealityPanelIdentityResolver


def _resolver_index(
    observations: Mapping[str, Any] | None,
    *,
    catalog: Mapping[str, Any] | None = None,
    identity_index: Mapping[str, tuple[str, ...]] | None = None,
    root: Path | None = None,
) -> _ObservationSourceIndex:
    """Keep precomputed identity matches when a caller supplies a catalog."""
    if identity_index is None:
        return _observation_source_index(observations, catalog=catalog, root=root)
    selected = _evidence_root(
        observations, catalog=catalog, root=root, identity_index=identity_index
    )
    if isinstance(identity_index, _ObservationSourceIndex):
        if identity_index.root == selected:
            return identity_index
        return _ObservationSourceIndex(identity_index, identity_index.exact, selected)
    index = _observation_source_index(observations, catalog=catalog, root=selected)
    if identity_index:
        return _ObservationSourceIndex(identity_index, index.exact, selected)
    return index


def _build_identity_resolver(
    observations: Mapping[str, Any] | None,
    *,
    comparison_rows: Iterable[Mapping[str, object]] | None = None,
    identity_index: Mapping[str, tuple[str, ...]],
    registry_check: bool = True,
) -> _RealityPanelIdentityResolver:
    if observations is None:
        raise TypeError("reality-panel identity resolution requires observations")
    return _RealityPanelIdentityResolver(
        observations=observations,
        comparison_rows=comparison_rows,
        identity_index=identity_index,
        registry_check=registry_check,
    )


def _build_reality_panel_identity_inputs(
    observations: Mapping[str, Any] | None,
    *,
    root: Path | None = None,
    catalog: Mapping[str, Any] | None = None,
    comparison_rows: Iterable[Mapping[str, object]] | None = None,
    identity_index: Mapping[str, tuple[str, ...]] | None = None,
) -> _RealityPanelIdentityInputs:
    """Build the catalog and caller-supplied comparison links as one input."""

    resolved_observations = catalog if catalog is not None else observations
    if resolved_observations is None:
        raise TypeError("reality-panel identity resolution requires observations")
    resolved_comparisons = (
        None if comparison_rows is None else tuple(comparison_rows)
    )
    resolved_index = _resolver_index(
        resolved_observations,
        catalog=observations,
        root=root,
        identity_index=identity_index,
    )
    resolver = _build_identity_resolver(
        resolved_observations,
        comparison_rows=resolved_comparisons,
        identity_index=resolved_index,
    )
    return _RealityPanelIdentityInputs(
        observations=resolved_observations,
        catalog=catalog,
        comparison_rows=resolved_comparisons or (),
        identity_index=resolved_index,
        resolver=resolver,
    )


def partition_panel_rows(
    rows: Iterable[Any],
    *,
    observations: Mapping[str, Any] | None = None,
    identity_index: Mapping[str, tuple[str, ...]] | None = None,
    resolver: _RealityPanelIdentityResolver | None = None,
    comparison_rows: Iterable[Mapping[str, object]] | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    """Split rows once at an output boundary into visible and withheld rows."""

    identity_resolver = resolver or _build_identity_resolver(
        observations,
        comparison_rows=comparison_rows,
        identity_index=_resolver_index(
            observations, catalog=catalog, identity_index=identity_index
        ),
    )
    public_rows: list[Any] = []
    held_out_rows: list[Any] = []
    from simulator.battery.stable_ids import (
        AmbiguousSeriesPointId,
        parse_series_point_id,
    )

    for row in rows:
        source_class = identity_resolver.source_class(row)
        ambiguous_unresolved_id = source_class == "unresolvable" and any(
            isinstance(parse_series_point_id(value), AmbiguousSeriesPointId)
            for _form, value in _row_identifier_values(row)
        )
        if source_class == "held-out" or (
            source_class == "unresolvable"
            and (catalog is not None or ambiguous_unresolved_id)
        ):
            held_out_rows.append(row)
        else:
            public_rows.append(row)
    return tuple(public_rows), tuple(held_out_rows)


def _nasa9_fit_aggregate_rows(
    rows: Iterable[Mapping[str, object]],
    resolver: _RealityPanelIdentityResolver,
) -> tuple[Mapping[str, object], ...]:
    """Keep public rows and reduce unresolved NASA-9 rows to count-only data."""

    from simulator.battery.enums import ResidualStatus
    from simulator.battery.compilation_tier import (
        _is_nasa9_fit_count_only_row,
        is_nasa9_fit_row,
        nasa9_fit_outcome,
    )

    source_rows = tuple(rows)
    _public_rows, withheld_rows = partition_panel_rows(
        source_rows, resolver=resolver, catalog=resolver.observations
    )
    withheld_ids = {id(row) for row in withheld_rows}
    aggregate_rows: list[Mapping[str, object]] = []
    for row in source_rows:
        is_count_only = _is_nasa9_fit_count_only_row(row)
        is_fit_row = is_nasa9_fit_row(row)
        project_count_only = is_count_only
        if not is_count_only and id(row) in withheld_ids:
            if resolver.source_class(row) != "unresolvable" or not is_fit_row:
                continue
            project_count_only = True
        elif not is_fit_row:
            aggregate_rows.append(row)
            continue

        outcome, refusal_reason = nasa9_fit_outcome(row)
        if project_count_only:
            count_row: dict[str, object] = {
                "comparison_channel": row.get("comparison_channel"),
                "quantity": row.get("quantity"),
                "outcome": outcome,
            }
            if refusal_reason is not None:
                count_row["refusal_reason"] = refusal_reason
            aggregate_rows.append(count_row)
            continue

        normalized_row = dict(row)
        normalized_row.pop("outcome", None)
        normalized_row["status"] = outcome
        if outcome in {ResidualStatus.REFUSED.value, ResidualStatus.EXCLUDED.value}:
            normalized_row.pop("value", None)
        if refusal_reason is None:
            normalized_row.pop("refusal_reason", None)
        else:
            normalized_row["refusal_reason"] = refusal_reason
        aggregate_rows.append(normalized_row)
    return tuple(aggregate_rows)


def public_observations(
    observations: Mapping[str, Any] | None,
    *,
    catalog: Mapping[str, Any] | None = None,
    identity_index: Mapping[str, tuple[str, ...]] | None = None,
    resolver: _RealityPanelIdentityResolver | None = None,
) -> Mapping[str, Any] | None:
    if observations is None:
        raise TypeError("reality-panel identity resolution requires observations")
    identity_resolver = resolver or _build_identity_resolver(
        observations,
        identity_index=_resolver_index(
            observations, catalog=catalog, identity_index=identity_index
        ),
    )
    public_rows, _held_out_rows = partition_panel_rows(
        observations.values(), resolver=identity_resolver, catalog=catalog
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
    identity_index: Mapping[str, tuple[str, ...]] | None = None,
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

    identity_resolver = resolver or _build_identity_resolver(
        observations,
        identity_index={} if identity_index is None else identity_index,
    )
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
    unresolved_counts: dict[str, int] = {}
    withheld_counts: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, Mapping) or is_store_stamp_payload(row):
            continue
        resolution = identity_resolver.resolve(row)
        if resolution.source_class == "unresolvable":
            reason = "catalog_identity_not_found"
            unresolved_counts[reason] = unresolved_counts.get(reason, 0) + 1
            record_panel_withhold(withheld_counts, resolution.source_class)
            continue
        if resolution.source_class == "held-out":
            record_panel_withhold(withheld_counts, resolution.source_class)
        source_id = resolution.source_id
        exposure_class = (
            "independent"
            if resolution.source_class == "held-out"
            else exposures.get(source_id)
        )
        if exposure_class is None:
            continue
        class_rows[exposure_class].append(row)
        class_sources[exposure_class].add(source_id)

    if not any(class_rows.values()) and not unresolved_counts:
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

    payload: dict[str, object] = {
        "panel_id": REALITY_PANEL_ID,
        "classes": classes,
        "headline_rows": headlines,
        "unresolved_counts": unresolved_counts,
    }
    withheld_records = panel_withheld_records(withheld_counts)
    if withheld_records:
        payload["withheld_counts"] = {
            str(row["reason"]): row["count"] for row in withheld_records
        }
    return payload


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
    unresolved_counts = panel.get("unresolved_counts")
    unresolved_counts = (
        unresolved_counts if isinstance(unresolved_counts, Mapping) else {}
    )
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
    if unresolved_counts:
        lines.extend(["", "Unresolved identities (aggregate only):"])
        lines.extend(
            f"- {reason}: {int(count)}"
            for reason, count in sorted(unresolved_counts.items())
        )
    withheld_counts = panel.get("withheld_counts")
    if isinstance(withheld_counts, Mapping) and withheld_counts:
        lines.extend(["", "Withheld rows by reason:"])
        lines.extend(
            f"- `{reason}`: {int(count)}"
            for reason, count in sorted(withheld_counts.items())
        )
    return lines
