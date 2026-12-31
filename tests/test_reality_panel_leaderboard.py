from __future__ import annotations

import gzip
import hashlib
import json
import re
import tarfile
from collections import Counter
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import battery_score as scorer_cli
from scripts import check_compilation_pin_sidecar as pin_sidecar_cli
import simulator.battery.score as score_module
import simulator.battery.leaderboard as leaderboard_module
from simulator.battery.enums import (
    EvidenceClass,
    Engine,
    ExecutionState,
    MetricOperation,
    Quantity,
    Rail,
    RefusalReason,
    ResidualStatus,
)
from simulator import engine_cache
from simulator.battery.leaderboard import (
    _leaderboard_with_panel_report,
    _markdown,
    _csv_text,
    _json_text,
    _reality_panel_csv_text,
    leaderboard,
    main,
)
from simulator.battery.reality_panel import (
    _build_identity_resolver,
    _load_reality_panel_observation_index,
    _normalized_identity_values,
    _observation_source_index,
    _row_identifier_values,
    load_reality_panel_report,
    PANEL_IDENTITY_FORMS,
    decide_reality_panel,
    partition_panel_rows,
    reality_panel_report_payloads,
    write_reality_panel_report,
)
from simulator.battery.records import (
    DecisionBand,
    Observation,
    ResidualNumeric,
    ResidualRefusal,
)
from simulator.battery.pins import (
    PinBandRecord,
    PinChannel,
    load_pins,
    migrate_pin_records,
    pin_failures,
    pin_to_plain,
)
from simulator.battery.score import (
    SCORE_ENGINE_SET,
    ScoreContext,
    _render_score_report_from_payloads_legacy,
    _write_headline_summary_from_accumulator_json,
    render_score_report,
    render_score_report_from_payloads,
    write_headline_summary_json,
    write_residuals_jsonl,
)
from simulator.battery.score_run import _score_store_to_jsonl
from tests.battery import factories as F


@pytest.fixture
def fresh_default_panel_identity_resolver():
    from simulator.battery import reality_panel

    resolver_cache = leaderboard_module._cached_default_panel_identity_resolver
    registry_cache = reality_panel._independent_identity_registry
    index_cache = reality_panel._load_reality_panel_observation_index

    def clear() -> None:
        resolver_cache.cache_clear()
        registry_clear = getattr(registry_cache, "cache_clear", None)
        if registry_clear is not None:
            registry_clear()
        index_cache.cache_clear()

    clear()
    yield
    clear()


def _use_synthetic_independent_source(
    monkeypatch,
    source_id: str,
    *,
    observation_id: str | None = None,
    rows: Iterable[Mapping[str, object]] = (),
) -> dict[str, object]:
    from functools import lru_cache

    from simulator.battery import compilation_tier, migrate, reality_panel

    catalog: dict[str, object] = {}
    panel_source_ids = {source_id}

    def add_observation(reference: str, observation_source: str) -> None:
        panel_source_ids.add(observation_source)
        catalog[reference] = SimpleNamespace(
            source_id=observation_source,
            observation_id=reference,
            experiment_id=f"{observation_source}::experiment::synthetic",
            locator=None,
            provenance=None,
        )

    if observation_id is not None:
        add_observation(observation_id, source_id)
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        candidate = row.get("candidate_observation")
        candidate = candidate if isinstance(candidate, Mapping) else {}
        reference = row.get("reference") or candidate.get("observation_id")
        observation_source = row.get("source_id") or candidate.get("source_id")
        if isinstance(reference, str) and isinstance(observation_source, str):
            add_observation(reference, observation_source)
    identity_index = reality_panel._observation_source_index(catalog)

    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: tuple(
            reality_panel.RealityPanelSource(
                panel_source,
                "independent" if panel_source == source_id else "diagnosis-exposed",
                "synthetic fixture",
            )
            for panel_source in sorted(panel_source_ids)
        ),
    )
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda *_args: frozenset({source_id}),
    )

    @lru_cache(maxsize=1)
    def synthetic_observation_index(_root, _sources=None):
        return catalog, identity_index

    monkeypatch.setattr(
        reality_panel,
        "_load_reality_panel_observation_index",
        synthetic_observation_index,
    )
    monkeypatch.setattr(
        compilation_tier, "_load_battery_compilation_comparisons", lambda _root: ()
    )
    monkeypatch.setattr(migrate, "load_aliases", lambda _path=None: {})
    leaderboard_module._cached_default_panel_identity_resolver.cache_clear()
    return catalog


def _row(
    source_id: str,
    observation_id: str,
    *,
    status: str = "match",
    value: str = "0.25",
) -> dict[str, object]:
    row: dict[str, object] = {
        "reference": observation_id,
        "source_id": source_id,
        "rail": "vapour",
        "status": status,
        "candidate_request": {"engine": "internal-analytical"},
        "candidate_observation": {
            "source_id": source_id,
            "observation_id": observation_id,
            "engine": {"name": "internal-analytical"},
            "identity": {
                "species": {"formula": "SiO"},
                "temperature_K": {"tag": "value", "value": "1800"},
            },
            "value": {"kind": "point", "point": "2"},
        },
    }
    if status == "refused":
        row["refusal"] = {"reason": "identity_unknown", "detail": {"reason": "fO2_Pa"}}
    else:
        row["numeric"] = {
            "operation": "dex",
            "unit": "dimensionless",
            "value": value,
        }
    return row


def _panel_free_json(text: str) -> str:
    payload = json.loads(text)
    payload.pop("reality_panels", None)
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, indent=2) + "\n"


def _panel_free_markdown(text: str) -> str:
    start = text.find("## Reality panel: reality-panel-v1")
    if start < 0:
        return text
    end = text.find("\n## Flagged strata", start)
    if end >= 0:
        return text[:start] + text[end + 1 :]
    return text[:start].rstrip() + "\n"


def _ledger_without_withhold_stamp(text: str) -> tuple[dict[str, object], list[str]]:
    """Stamp and body with the withhold count removed.

    The count is the visible record of a withheld row. It is not an identity,
    so two ledgers may differ there and still hide the same rows.
    """

    lines = [line for line in text.splitlines() if line.strip()]
    stamp = json.loads(lines[0])
    stamp.pop("panel_withheld", None)
    return stamp, lines[1:]


def _assert_ledgers_hide_the_same_rows(full: str, public: str) -> None:
    from simulator.battery.reality_panel import PANEL_WITHHOLD_HELD_OUT

    full_stamp, full_body = _ledger_without_withhold_stamp(full)
    public_stamp, public_body = _ledger_without_withhold_stamp(public)
    assert full_body == public_body
    assert full_stamp == public_stamp
    full_withheld = json.loads(full.splitlines()[0]).get("panel_withheld") or []
    public_withheld = json.loads(public.splitlines()[0]).get("panel_withheld") or []

    def _count(records: object) -> int:
        if not isinstance(records, list):
            return 0
        return sum(
            int(row.get("count") or 0)
            for row in records
            if isinstance(row, dict) and row.get("reason") == PANEL_WITHHOLD_HELD_OUT
        )

    # The full ledger contains the public ledger's rows plus held-out rows.
    # The extra rows are a larger count, not a body line.
    assert _count(full_withheld) > _count(public_withheld)


def _reality_panel_section(text: str) -> str:
    start = text.find("## Reality panel: reality-panel-v1")
    if start < 0:
        return ""
    end = text.find("\n## ", start + 1)
    return text[start:] if end < 0 else text[start:end]


def _write_archive(path: Path, rows: list[dict[str, object]]) -> None:
    residuals = path.with_suffix(".jsonl")
    residuals.write_text(
        json.dumps({"kind": "battery_store_stamp", "residual_format": 2, "revision": "fixture"})
        + "\n"
        + "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )
    with tarfile.open(path, "w:gz") as bundle:
        bundle.add(residuals, arcname="data/battery/residuals.jsonl")


def test_leaderboard_suppresses_independent_rows_without_a_verified_sidecar(
    monkeypatch,
) -> None:
    from simulator.battery import reality_panel

    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    independent_source = "kems-023-demaria-1973"
    rows = [
        _row(independent_source, f"{independent_source}::synthetic-held-out-row"),
        _row(
            "tyurnina-2023-sro-al2o3-sio2-vaporization",
            "synthetic-refused-row",
            status="refused",
        ),
        _row("synthetic-source", "synthetic-unrelated-row", value="0.1"),
    ]
    catalog = {
        str(row["reference"]): {
            "source_id": row["source_id"],
            "observation_id": row["reference"],
            "experiment_id": f"{row['source_id']}::experiment::one",
        }
        for row in rows
    }

    result, panel = _leaderboard_with_panel_report(
        rows, feedstock="all", level="row", limit=10, catalog=catalog
    )
    public_result = leaderboard(
        rows, feedstock="all", level="row", limit=10, catalog=catalog
    )
    markdown = _markdown(result, reality_panel=panel)
    assert set(public_result) == {
        "schema",
        "filters",
        "total",
        "limit",
        "offset",
        "rows",
        "reality_panels",
    }
    assert public_result["schema"] == "battery-leaderboard.v1"
    assert public_result["total"] == 1
    assert [row["observation_id"] for row in public_result["rows"]] == [
        "synthetic-unrelated-row"
    ]
    assert "synthetic-held-out-row" not in json.dumps(public_result)
    assert "synthetic-refused-row" not in json.dumps(public_result)
    assert "synthetic-held-out-row" not in markdown
    assert "synthetic-refused-row" not in markdown
    assert panel == {
        "panel_id": "reality-panel-v1",
        "omitted": "partial_run",
    }
    assert public_result["reality_panels"] == panel
    assert "Panel omitted: partial_run." in markdown

    grouped = leaderboard(
        rows, feedstock="all", level="group", limit=10, catalog=catalog
    )
    assert grouped["total"] == 1
    assert "synthetic-held-out-row" not in json.dumps(grouped)


_PANEL_OUTPUT_PATH_REGISTRY = (
    "score-report.md",
    "score-summary.json",
    "leaderboard.csv",
    "streamed-scoring",
    "direct-scoring",
    "report-only",
    "leaderboard-group",
    "leaderboard-rows",
    "pin_failures",
    "check_compilation_pin_sidecar",
    "archive",
    "payload-markdown",
)
_REAL_PANEL_SOURCE = "kems-023-demaria-1973"
_REAL_PANEL_OBSERVATION_ID = (
    "kems-023-demaria-1973::demaria_1973_na_psat_table1_this_work::"
    "T=1400.0:row=10017:h=60df169fee87"
)
_REAL_PANEL_SERIES_POINT_ID = f"{_REAL_PANEL_OBSERVATION_ID}#t1400v1"
_REAL_PANEL_RECORD_ID = "demaria_1973_na_psat_table1_this_work"
_REAL_PANEL_EXPERIMENT_ID = (
    "48e345db1dccb49ce5f03a8e1fd763d0815af54206355856f29c6b72fa815562"
    "::experiment::demaria-1973-this-work-kems"
)
_MATRIX_REFERENCE = "public-matrix-reference"
_MATRIX_RESIDUAL = "7.123456"
_MATRIX_PREDICTION = "8.654321"
_MATRIX_CENTRE = "3.141593"
_MATRIX_BAND = "0.271828"


def _matrix_observations(
    catalog: dict[str, object] | None = None,
) -> dict[str, Observation]:
    catalog = catalog or _load_reality_panel_observation_index(
        leaderboard_module.ROOT, sources=(_REAL_PANEL_SOURCE,)
    )[0]
    record = catalog.get(_REAL_PANEL_OBSERVATION_ID)
    assert record is not None
    assert isinstance(record, Observation)
    return {record.observation_id: record}


def _matrix_legacy_comparison_key() -> tuple[str, str]:
    from simulator.battery.pins import _pin_comparison_key

    legacy = (
        f"janaf::{_REAL_PANEL_RECORD_ID}:T=1800::"
        "nasa_cea_9::delta_fG_kJ_mol"
    )
    canonical = _pin_comparison_key(legacy)
    assert canonical is not None
    return legacy, canonical


def _heldout_row_for_identity_form(
    form: str,
    *,
    public_reference: str | None = None,
) -> tuple[
    dict[str, object],
    tuple[dict[str, object], ...],
    object | None,
]:
    legacy_key, canonical_key = _matrix_legacy_comparison_key()
    row = {
        "key": f"{_MATRIX_REFERENCE}::delta_fG::thermochemistry::internal-analytical",
        "reference": _MATRIX_REFERENCE,
        "rail": "vapour",
        "status": "match",
        "source_relation": "independent",
        "score_eligible": True,
        "numeric": {
            "operation": "dex",
            "unit": "dimensionless",
            "value": _MATRIX_RESIDUAL,
            "decision_band": {
                "unit": "dimensionless",
                "value": _MATRIX_BAND,
                "rule": "identity matrix fixture",
            },
        },
        "candidate_request": {
            "engine": "internal-analytical",
            "quantity": "delta_fG",
        },
        "candidate_observation": {
            "identity": {
                "species": {"formula": "SiO"},
                "temperature_K": {"tag": "value", "value": "1800"},
            },
            "value": {"kind": "point", "point": _MATRIX_PREDICTION},
        },
    }
    # Remove every attribution field before adding the one under test.
    row.pop("key")
    row.pop("reference")
    for name in ("source_id", "reference_id", "observation_id", "experiment_id"):
        row.pop(name, None)
    row["candidate_observation"].pop("identity", None)
    row["candidate_request"].pop("quantity", None)

    comparisons: tuple[dict[str, object], ...] = ()
    typed_residual = None
    if form == "source_id":
        row[form] = _REAL_PANEL_SOURCE
    elif form == "candidate":
        row[form] = _REAL_PANEL_OBSERVATION_ID
        if public_reference is None:
            raise AssertionError("candidate matrix row needs a public reference")
        typed_residual = F.residual(
            key=f"{public_reference}::delta_fG::thermochemistry::internal-analytical",
            reference=public_reference,
            candidate=_REAL_PANEL_OBSERVATION_ID,
            status=ResidualStatus.MATCH,
            rail=Rail.THERMOCHEMISTRY,
            numeric=ResidualNumeric(
                MetricOperation.DEX,
                "dimensionless",
                Decimal(_MATRIX_RESIDUAL),
                DecisionBand(Decimal(_MATRIX_BAND), "dimensionless", "matrix"),
            ),
        )
    elif form in {
        "reference",
        "reference_id",
        "observation_id",
        "candidate",
        "experiment_id",
    }:
        row[form] = (
            _REAL_PANEL_EXPERIMENT_ID
            if form == "experiment_id"
            else _REAL_PANEL_SERIES_POINT_ID
            if form == "reference_id"
            else _REAL_PANEL_OBSERVATION_ID
        )
    elif form.startswith("candidate_observation."):
        field = form.split(".", 1)[1]
        row["candidate_observation"][field] = (
            _REAL_PANEL_SOURCE
            if field == "source_id"
            else _REAL_PANEL_EXPERIMENT_ID
            if field == "experiment_id"
            else _REAL_PANEL_OBSERVATION_ID
        )
    elif form.startswith("candidate_request."):
        field = form.split(".", 1)[1]
        row["candidate_request"][field] = (
            _REAL_PANEL_EXPERIMENT_ID
            if field == "experiment_id"
            else _REAL_PANEL_OBSERVATION_ID
        )
    elif form == "typed_residual.reference":
        row["reference"] = _REAL_PANEL_OBSERVATION_ID
        typed_residual = F.residual(
            key=(
                f"{_REAL_PANEL_OBSERVATION_ID}::delta_fG::"
                "thermochemistry::internal-analytical"
            ),
            reference=_REAL_PANEL_OBSERVATION_ID,
            status=ResidualStatus.MATCH,
            rail=Rail.THERMOCHEMISTRY,
            numeric=ResidualNumeric(
                MetricOperation.DEX,
                "dimensionless",
                Decimal(_MATRIX_RESIDUAL),
                DecisionBand(Decimal(_MATRIX_BAND), "dimensionless", "matrix"),
            ),
        )
    elif form == "canonical-conversion":
        row["key"] = (
            f"{_REAL_PANEL_OBSERVATION_ID}:T=1800::delta_fG::"
            "thermochemistry::internal-analytical"
        )
        row["reference"] = _MATRIX_REFERENCE
        row["comparison_key"] = canonical_key
        comparisons = (
            {
                "reference_id": _REAL_PANEL_OBSERVATION_ID,
                "comparison_key": canonical_key,
                "quantity": "delta_fG",
                "comparison_channel": "nasa_cea_9",
                "status": "match",
                "value": _MATRIX_RESIDUAL,
                "band": _MATRIX_BAND,
            },
        )
    elif form == "comparison_key":
        row["comparison_key"] = _REAL_PANEL_OBSERVATION_ID
    elif form == "legacy-observation-id":
        row["observation_id"] = _REAL_PANEL_RECORD_ID
    elif form == "legacy-experiment-id":
        row["experiment_id"] = "demaria-1973-this-work-kems"
    elif form == "legacy-record-temperature-id":
        row["key"] = (
            f"{_REAL_PANEL_RECORD_ID}:T=1800::delta_fG::"
            "thermochemistry::internal-analytical"
        )
    elif form == "standalone-comparison-key":
        row["comparison_key"] = legacy_key
    elif form == "opaque-key-only-residual":
        opaque_key = "opaque-comparison-key-only"
        row["key"] = opaque_key
        row["reference"] = opaque_key
        row["comparison_key"] = opaque_key
        row.pop("source_id", None)
        candidate_observation = row["candidate_observation"]
        assert isinstance(candidate_observation, dict)
        for identity_field in ("source_id", "observation_id", "experiment_id", "id"):
            candidate_observation.pop(identity_field, None)
        comparisons = (
            {
                "reference_id": _REAL_PANEL_OBSERVATION_ID,
                "comparison_key": opaque_key,
                "quantity": "p_partial",
                "comparison_channel": "nasa_cea_9",
                "status": "match",
                "value": _MATRIX_RESIDUAL,
                "band": _MATRIX_BAND,
            },
        )
        typed_residual = F.residual(
            key=opaque_key,
            reference=opaque_key,
            status=ResidualStatus.MATCH,
            rail=Rail.VAPOUR,
            numeric=ResidualNumeric(
                MetricOperation.DEX,
                "dimensionless",
                Decimal(_MATRIX_RESIDUAL),
                DecisionBand(Decimal(_MATRIX_BAND), "dimensionless", "matrix"),
            ),
        )
    elif form == "public-reference-linked-independent-comparison":
        assert public_reference
        opaque_key = "opaque-public-reference-linked-to-independent-comparison"
        row["key"] = opaque_key
        row["reference"] = public_reference
        row["comparison_key"] = opaque_key
        comparisons = (
            {
                "reference_id": _REAL_PANEL_OBSERVATION_ID,
                "comparison_key": opaque_key,
                "quantity": "p_partial",
                "comparison_channel": "nasa_cea_9",
                "status": "match",
                "value": _MATRIX_RESIDUAL,
                "band": _MATRIX_BAND,
            },
        )
        typed_residual = F.residual(
            key=opaque_key,
            reference=public_reference,
            status=ResidualStatus.MATCH,
            rail=Rail.VAPOUR,
            score_eligible=True,
            candidate=public_reference,
            numeric=ResidualNumeric(
                MetricOperation.DEX,
                "dimensionless",
                Decimal(_MATRIX_RESIDUAL),
                DecisionBand(Decimal(_MATRIX_BAND), "dimensionless", "matrix"),
            ),
        )
    elif form == "alias":
        row["aliases"] = [
            f"{_REAL_PANEL_OBSERVATION_ID}:T=1800::delta_fG::"
            "thermochemistry::internal-analytical"
        ]
    elif form in {"key", "old_key", "new_key"}:
        row[form] = (
            f"{_REAL_PANEL_OBSERVATION_ID}:T=1800::delta_fG::"
            "thermochemistry::internal-analytical"
        )
    else:
        raise AssertionError(f"unlisted reality-panel identity form: {form}")
    if form != "standalone-comparison-key":
        if "key" not in row:
            row["key"] = (
                f"{row.get('reference', _MATRIX_REFERENCE)}::delta_fG::"
                "thermochemistry::internal-analytical"
            )
        if "reference" not in row:
            row["reference"] = _MATRIX_REFERENCE
    return row, comparisons, typed_residual


def _matrix_pin_record(
    reference: str,
    *,
    compilation: bool,
    legacy_key: str,
    opaque: bool = False,
):
    return PinBandRecord(
        key=(
            "janaf::delta_fG::thermochemistry::nasa_cea_9"
            if opaque
            else f"{reference}::delta_fG::thermochemistry::"
            f"{'nasa_cea_9' if compilation else 'internal-analytical'}"
        ),
        aliases=(legacy_key,) if compilation else (),
        expected_outcome="match",
        evidence="held-out identity matrix",
        centre=Decimal(_MATRIX_CENTRE),
        metric_operation=MetricOperation.ABSOLUTE.value,
        metric_unit="dimensionless",
        pin_band_value=Decimal(_MATRIX_BAND),
        pin_band_unit="dimensionless",
    )


def _headline_numeric_event_count(markdown: str) -> int:
    start = markdown.find("| rail | engine | numeric events |")
    if start < 0:
        return 0
    end = markdown.find("\n## ", start)
    table = markdown[start:] if end < 0 else markdown[start:end]
    total = 0
    for line in table.splitlines()[2:]:
        if not line.startswith("| ") or line.startswith("|---"):
            continue
        cells = [cell.strip() for cell in line.split("|")[1:-1]]
        if len(cells) >= 3:
            try:
                total += int(cells[2])
            except ValueError:
                continue
    return total


def _matrix_observation_context(
    root: Path,
    catalog: dict[str, dict[str, object]],
    *,
    exact_identity: str | None = None,
) -> ScoreContext:
    work = F.work(_REAL_PANEL_SOURCE)
    observations = _matrix_observations(catalog)
    from simulator.battery.reality_panel import load_reality_panel

    independent_sources = {
        source.source_id
        for source in load_reality_panel()
        if source.exposure_class == "independent"
    }
    from simulator.battery.stable_ids import (
        AmbiguousSeriesPointId,
        parse_series_point_id,
    )

    public_observation = next(
        observation
        for observation in catalog.values()
        if observation.source_id not in independent_sources
        and isinstance(
            parse_series_point_id(observation.observation_id),
            AmbiguousSeriesPointId,
        )
    )
    observations[public_observation.observation_id] = public_observation
    if exact_identity in catalog:
        observations[exact_identity] = catalog[exact_identity]
    observation = next(iter(observations.values()))
    experiment = F.tabulation_experiment(
        observation.experiment_id, work_id=work.work_id
    )
    return ScoreContext(
        {work.work_id: work},
        {experiment.experiment_id: experiment},
        observations,
        root=root,
    )


def _matrix_output(
    output_path: str,
    form: str,
    row: dict[str, object],
    comparisons: tuple[dict[str, object], ...],
    *,
    typed_residual: object | None = None,
    pin_reference: str | None = None,
    archive_expected_total: int = 0,
    catalog: dict[str, dict[str, object]],
    root: Path,
    resolver,
    monkeypatch,
    capsys,
) -> tuple[str, int]:
    class _MatrixResidual(dict):
        @property
        def candidate(self):
            return self.get("candidate")

    battery = root / "data" / "battery"
    battery.mkdir(parents=True, exist_ok=True)
    score_engines = (Engine.INTERNAL_ANALYTICAL,)
    score_filters = scorer_cli._scoring_filter_record(
        engines=score_engines,
        rail=None,
        work_id=None,
        limit=None,
        species_formulas=(),
    )
    score_directory = scorer_cli._scoring_output_directory(
        root, score_filters, subset=scorer_cli._is_subset_run(score_filters)
    )
    score_directory.mkdir(parents=True, exist_ok=True)
    context = _matrix_observation_context(
        root, catalog, exact_identity=str(row.get("reference") or "")
    )
    public_rows, _held_out_rows = partition_panel_rows((row,), resolver=resolver)
    stamp = {
        "kind": "battery_store_stamp",
        "residual_format": 2,
        "revision": "identity-matrix",
        "rows_in": 1,
        "observations": 1,
        "works": 1,
        "experiments": 1,
        "queue": 0,
        "hard_issues": 0,
    }
    monkeypatch.setattr(score_module, "load_score_context", lambda _root=None, *, sources=None: context)
    monkeypatch.setattr(score_module, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(scorer_cli, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(scorer_cli, "load_score_context", lambda _root=None, *, sources=None: context)
    context_identity_index = _observation_source_index(context.observations)
    monkeypatch.setattr(
        pin_sidecar_cli,
        "_load_reality_panel_observation_index",
        lambda _root, _sources=None: (context.observations, context_identity_index),
    )
    monkeypatch.setattr(scorer_cli, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(scorer_cli, "load_residuals_stamp", lambda _path: stamp)
    monkeypatch.setattr(scorer_cli, "emit_store_stamp_mismatch_warning", lambda *_: None)
    monkeypatch.setattr(scorer_cli, "load_legacy_score_rows", lambda _root=None: ())
    monkeypatch.setattr(scorer_cli, "status_diff_rows", lambda **_kwargs: ([], []))
    monkeypatch.setattr(scorer_cli, "_attach_engine_cache_summary", lambda *_: None)
    monkeypatch.setattr(
        scorer_cli, "format_nasa9_fit_comparison_stratum", lambda report, _data: report
    )
    monkeypatch.setattr(
        scorer_cli, "nasa9_fit_comparison_report_data", lambda values: tuple(values)
    )

    residuals = score_directory / "residuals.jsonl"
    residuals.write_text(
        json.dumps(stamp) + "\n" + json.dumps(row, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    comparison_path = score_directory / "compilation-comparisons.jsonl"
    comparison_path.write_text(
        "".join(json.dumps(item, sort_keys=True) + "\n" for item in comparisons),
        encoding="utf-8",
    )
    store_comparison_path = battery / "compilation-comparisons.jsonl"
    store_comparison_path.write_text(
        "".join(json.dumps(item, sort_keys=True) + "\n" for item in comparisons),
        encoding="utf-8",
    )
    legacy_key, _canonical_key = _matrix_legacy_comparison_key()
    reference = pin_reference or str(row.get("reference") or _MATRIX_REFERENCE)
    normal_pin = _matrix_pin_record(reference, compilation=False, legacy_key=legacy_key)
    compilation_pin = _matrix_pin_record(
        reference, compilation=True, legacy_key=legacy_key, opaque=True
    )
    pins_path = battery / "pins.yaml"
    pins_path.write_text(
        json.dumps({"pin_band_records": [pin_to_plain(normal_pin)]}),
        encoding="utf-8",
    )

    def fresh_score_files():
        pins_path.write_text(
            json.dumps({"pin_band_records": [pin_to_plain(compilation_pin)]}),
            encoding="utf-8",
        )
        stale_panel_path = scorer_cli._reality_panel_sidecar_path(score_directory)
        stale_panel_path.write_text("previous sidecar", encoding="utf-8")

        def score_fixture(
            score_context: ScoreContext,
            path: Path,
            *,
            engines=None,
            identity_inputs=None,
            **_kwargs,
        ):
            stream = score_module._ResidualJsonlStream(
                path,
                root=root,
                store_stamp=stamp,
                observations=score_context.observations,
                catalog=_kwargs.get("catalog"),
                identity_inputs=identity_inputs,
            )
            try:
                stream.append_payload_line(
                    json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
                )
                stream.finalize(context=score_context, engines=engines)
                return stream.count, SimpleNamespace(
                    family_band_values={},
                    headline_band_values={},
                    tier_band_values={},
                    aggregate=stream.report_aggregate,
                    held_out_panel_rows=tuple(stream.panel_rows),
                    shard_failures=(),
                    engine_cache_counters={},
                    engine_cache_runtime_identities={},
                    selected_reference_count=0,
                )
            finally:
                stream.close()

        def write_comparisons(_context, path, **_kwargs):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                "".join(
                    json.dumps(item, sort_keys=True) + "\n"
                    for item in comparisons
                ),
                encoding="utf-8",
            )

        monkeypatch.setattr(scorer_cli, "_score_store_to_jsonl", score_fixture)
        monkeypatch.setattr(
            scorer_cli, "_write_compilation_comparisons_jsonl", write_comparisons
        )
        original_replace = scorer_cli.os.replace

        def check_panel_is_invalidated_before_ledger_replace(source, destination):
            if Path(destination) == residuals:
                assert not stale_panel_path.exists()
            return original_replace(source, destination)

        with monkeypatch.context() as write_order_patch:
            write_order_patch.setattr(
                scorer_cli.os, "replace", check_panel_is_invalidated_before_ledger_replace
            )
            assert scorer_cli.main(
                ["--root", str(root), "--engines", "internal-analytical"]
            ) == 0
        fresh_ledger = tuple(
            json.loads(line)
            for line in residuals.read_text(encoding="utf-8").splitlines()
            if line and not score_module.is_store_stamp_payload(json.loads(line))
        )
        fresh_comparisons = tuple(
            json.loads(line)
            for line in comparison_path.read_text(encoding="utf-8").splitlines()
            if line
        )
        assert fresh_ledger == public_rows, form
        assert fresh_comparisons == partition_panel_rows(
            comparisons, resolver=resolver
        )[0]
        fresh_console = capsys.readouterr()
        return (
            (score_directory / "score-report.md").read_text(encoding="utf-8"),
            json.loads((score_directory / "score-summary.json").read_text(encoding="utf-8")),
            fresh_console.out + fresh_console.err,
        )

    if output_path == "score-report.md":
        output = render_score_report_from_payloads(
            (row,),
            engines=(Engine.INTERNAL_ANALYTICAL,),
            hostname="identity-matrix",
            observations=context.observations,
            catalog=context.observations,
            output_directory=score_directory,
        )
        return output, _headline_numeric_event_count(output)
    if output_path == "score-summary.json":
        path = score_directory / "score-summary.json"
        score_module.write_headline_summary_from_payloads_json(
            (row,),
            path,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            observations=context.observations,
            catalog=context.observations,
        )
        output = path.read_text(encoding="utf-8")
        records = json.loads(output).get("records", ())
        contributing_count = sum(
            int(record.get("n_scored") or record.get("n") or 0)
            for record in records
            if isinstance(record, dict) and record.get("tier") == "all_numeric"
        )
        return output, contributing_count
    if output_path in {"leaderboard.csv", "leaderboard-group", "leaderboard-rows"}:
        level = "group" if output_path == "leaderboard-group" else "row"
        result, _panel = _leaderboard_with_panel_report(
            (row,),
            feedstock="all",
            level=level,
            limit=10,
            resolver=resolver,
            catalog=context.observations,
        )
        rendered = (
            _csv_text(result)
            if output_path == "leaderboard.csv"
            else _json_text(result)
        )
        return rendered, int(result["total"])
    if output_path == "streamed-scoring":
        stream = score_module._ResidualJsonlStream(
            battery / "residuals.jsonl",
            root=root,
            store_stamp=stamp,
            observations=context.observations,
            catalog=context.observations,
            identity_index=context_identity_index,
            comparison_rows=comparisons,
        )
        try:
            if typed_residual is None:
                for unfiltered_row in (row,):
                    stream.append_payload_line(
                        json.dumps(
                            unfiltered_row, sort_keys=True, separators=(",", ":")
                        ).encode()
                    )
            else:
                stream.append(typed_residual, None)
            stream.finalize(context=context, engines=(Engine.INTERNAL_ANALYTICAL,))
            return stream.partial_path.read_text(encoding="utf-8"), stream.count
        finally:
            stream.close()
    if output_path == "direct-scoring":
        path = battery / "direct-residuals.jsonl"
        with monkeypatch.context() as direct_row_patch:
            direct_row_patch.setattr(
                score_module,
                "dumps_residual_line",
                lambda residual, *_args: json.dumps(residual),
            )
            residual_input = (_MatrixResidual(row),)
            score_module.write_residuals_jsonl(
                residual_input,
                context.observations,
                path,
                root=root,
                catalog=context.observations,
            )
        data_rows = tuple(
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if line and not score_module.is_store_stamp_payload(json.loads(line))
        )
        return path.read_text(encoding="utf-8"), len(data_rows)
    if output_path == "report-only":
        pins_path.write_text(
            json.dumps({"pin_band_records": [pin_to_plain(compilation_pin)]}),
            encoding="utf-8",
        )
        fresh_markdown, fresh_summary, fresh_console = fresh_score_files()
        residuals.write_text(
            json.dumps(stamp) + "\n" + json.dumps(row, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        (battery / "compilation-comparisons.jsonl").write_bytes(
            comparison_path.read_bytes()
        )
        assert scorer_cli.main(
            [
                "--root",
                str(root),
                "--report-only",
                "--engines",
                "internal-analytical",
            ]
        ) == 0
        report_only_console = capsys.readouterr()
        markdown = (battery / "score-report.md").read_text(encoding="utf-8")
        summary = json.loads(
            (battery / "score-summary.json").read_text(encoding="utf-8")
        )
        opaque_pin_outputs = (
            fresh_markdown,
            json.dumps(fresh_summary),
            fresh_console,
            markdown,
            json.dumps(summary),
            report_only_console.out + report_only_console.err,
        )
        pin_identity_values = (
            compilation_pin.key,
            *compilation_pin.aliases,
            str(compilation_pin.centre),
            str(compilation_pin.pin_band_value),
        )
        assert all(
            value not in output
            for output in opaque_pin_outputs
            for value in pin_identity_values
        )
        assert "held_out_panel_pin" in fresh_markdown
        fresh_pin_heading = fresh_markdown.find("## Pin failures")
        report_pin_heading = markdown.find("## Pin failures")
        assert fresh_pin_heading >= 0 and report_pin_heading >= 0
        fresh_pin_end = fresh_markdown.find("\n## ", fresh_pin_heading + 1)
        report_pin_end = markdown.find("\n## ", report_pin_heading + 1)
        assert fresh_pin_end >= 0 and report_pin_end >= 0
        assert fresh_markdown[fresh_pin_heading:fresh_pin_end] == markdown[
            report_pin_heading:report_pin_end
        ]
        assert "pin_failures=1" in fresh_console
        assert "pin_failures=1" in report_only_console.out + report_only_console.err
        return (
            "".join(opaque_pin_outputs),
            max(
                _headline_numeric_event_count(fresh_markdown),
                sum(
                    int(record.get("n_scored") or record.get("n") or 0)
                    for record in fresh_summary.get("records", ())
                    if isinstance(record, dict)
                ),
                _headline_numeric_event_count(markdown),
                sum(
                    int(record.get("n_scored") or record.get("n") or 0)
                    for record in summary.get("records", ())
                    if isinstance(record, dict)
                ),
            ),
        )
    if output_path in {"pin_failures", "check_compilation_pin_sidecar"}:
        if output_path == "pin_failures":
            fresh_score_files()
            comparisons_out: list[dict[str, str]] = []
            exported_comparisons = tuple(
                json.loads(line)
                for line in comparison_path.read_text(encoding="utf-8").splitlines()
                if line
            )
            exported_resolver = _build_identity_resolver(
                context.observations,
                comparison_rows=exported_comparisons,
                identity_index=context_identity_index,
            )
            failures = pin_failures(
                tuple(score_module.load_residuals_jsonl(residuals)),
                (compilation_pin,),
                compilation_comparisons=exported_comparisons,
                observations=context.observations,
                resolver=exported_resolver,
                comparisons=comparisons_out,
            )
            assert failures == [
                {
                    "reason": "held_out_panel_pin",
                    "unattributed_unmatched_count": 1,
                }
            ]
            rendered = json.dumps({"failures": failures, "comparisons": comparisons_out})
            detail_count = sum("key" in failure for failure in failures)
            return rendered, detail_count
        pins_path.write_text(
            json.dumps({"pin_band_records": [pin_to_plain(compilation_pin)]}),
            encoding="utf-8",
        )
        checker_status = pin_sidecar_cli.main(
            [
                "--residuals",
                str(residuals),
                "--sidecar",
                str(comparison_path),
                "--pins",
                str(pins_path),
            ]
        )
        assert checker_status == 0
        output = capsys.readouterr().out
        pins_total = re.search(r"\bpins_total=(\d+)\b", output)
        assert pins_total is not None, output
        assert int(pins_total.group(1)) == 1
        assert "held_out=1" in output
        assert '"held_out_panel_pin": 1' in output
        assert "unmatched=0" in output
        assert "janaf::" not in output
        return output, 0
    if output_path == "archive":
        archive = root / "matrix.tgz"
        archive_ledger = score_directory / "archive-residuals.jsonl"
        archive_ledger.write_text(
            json.dumps(stamp)
            + "\n"
            + json.dumps(row, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
        with tarfile.open(archive, "w:gz") as bundle:
            bundle.add(archive_ledger, arcname="data/battery/residuals.jsonl")
            bundle.add(
                store_comparison_path,
                arcname="data/battery/compilation-comparisons.jsonl",
            )
        monkeypatch.setattr(
            leaderboard_module,
            "_default_panel_identity_resolver",
            lambda **_kwargs: resolver,
        )
        output_file = root / "leaderboard.json"
        assert leaderboard_module.main(
            [
                "--archive",
                str(archive),
                "--feedstock",
                "all",
                "--format",
                "json",
                "--out",
                str(output_file),
            ]
        ) == 0
        output = output_file.read_text(encoding="utf-8")
        archive_console = capsys.readouterr()
        actual_total = int(json.loads(output)["total"])
        assert actual_total == archive_expected_total
        return (
            output + archive_console.out + archive_console.err,
            actual_total,
        )
    if output_path == "payload-markdown":
        output = render_score_report_from_payloads(
            (row,),
            engines=(Engine.INTERNAL_ANALYTICAL,),
            hostname="identity-matrix-payload",
            observations=context.observations,
            catalog=context.observations,
            output_directory=score_directory,
        )
        return output, _headline_numeric_event_count(output)
    raise AssertionError(f"unregistered panel output path: {output_path}")


def test_reality_panel_identity_output_matrix(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    assert set(PANEL_IDENTITY_FORMS) == {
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
    }
    sentinels = (
        _MATRIX_RESIDUAL,
        _MATRIX_PREDICTION,
        _MATRIX_CENTRE,
        _MATRIX_BAND,
    )
    from simulator.battery import reality_panel

    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    public_source = "synthetic-public-series-source"
    held_out = F.observation(
        _REAL_PANEL_OBSERVATION_ID,
        _REAL_PANEL_EXPERIMENT_ID,
        F.o2_identity(),
        Decimal("0"),
        source_id=_REAL_PANEL_SOURCE,
    )
    public_point_id = (
        f"{public_source}::synthetic-record::T=1400.0:row=1:h=synthetic-hash"
    )
    public_observation = F.observation(
        public_point_id,
        f"{public_source}::experiment::identity-matrix-public",
        F.o2_identity(),
        Decimal("0"),
        source_id=public_source,
    )
    tyurnina_id = (
        "tyurnina-2023-sro-al2o3-sio2-vaporization::"
        "tyurnina_2023_sro_al2o3_sio2_vaporization_p005_t02_sample1_tmelt"
    )
    tyurnina_source = "tyurnina-2023-sro-al2o3-sio2-vaporization"
    tyurnina_observation = F.observation(
        tyurnina_id,
        f"{tyurnina_source}::experiment::identity-matrix-legacy",
        F.o2_identity(),
        Decimal("0"),
        source_id=tyurnina_source,
    )
    catalog = {
        row.observation_id: row
        for row in (held_out, public_observation, tyurnina_observation)
    }
    identity_index = _observation_source_index(catalog)
    matrix_failures: list[str] = []
    from simulator.battery.stable_ids import (
        AmbiguousSeriesPointId,
        parse_series_point_id,
    )

    ambiguous_catalog_key = public_observation.observation_id
    assert isinstance(
        parse_series_point_id(ambiguous_catalog_key), AmbiguousSeriesPointId
    )
    if _build_identity_resolver(catalog, identity_index=identity_index).source_ids(
        {"reference": tyurnina_id}
    ) != (tyurnina_source,):
        matrix_failures.append("Tyurnina legacy observation id did not resolve")

    matrix_cells = (
        *PANEL_IDENTITY_FORMS,
        "canonical-conversion",
        "legacy-observation-id",
        "legacy-experiment-id",
        "legacy-record-temperature-id",
        "standalone-comparison-key",
        "opaque-key-only-residual",
        "public-reference-linked-independent-comparison",
    )
    for form in matrix_cells:
        row, comparisons, typed_residual = _heldout_row_for_identity_form(
            form,
            public_reference=(
                public_observation.observation_id
                if form
                in {
                    "candidate",
                    "public-reference-linked-independent-comparison",
                }
                else None
            ),
        )
        if form == "standalone-comparison-key":
            legacy_key, _canonical_key = _matrix_legacy_comparison_key()
            assert comparisons == ()
            assert dict(_row_identifier_values(row)) == {
                "comparison_key": legacy_key
            }
        resolver = _build_identity_resolver(
            catalog,
            comparison_rows=comparisons,
            identity_index=identity_index,
        )
        if form == "public-reference-linked-independent-comparison":
            assert resolver.source_class(row) == "held-out"
            assert typed_residual is not None
            assert resolver.source_class(typed_residual) == "held-out"
        if form == "opaque-key-only-residual":
            assert resolver.source_class(row) == "held-out"
            assert resolver.source_class(
                row, matched_row=comparisons[0]
            ) == "held-out"
            panel = reality_panel_report_payloads(
                (row,), resolver=resolver, engines=(Engine.INTERNAL_ANALYTICAL,)
            )
            assert panel is not None
            assert panel["unresolved_counts"] == {}
        public_rows, held_out_rows = partition_panel_rows((row,), resolver=resolver)
        if public_rows or held_out_rows != (row,):
            matrix_failures.append(f"partition/{form}: held-out row remained public")
        if typed_residual is not None:
            if partition_panel_rows((typed_residual,), resolver=resolver) != (
                (),
                (typed_residual,),
            ):
                matrix_failures.append(
                    f"partition/typed residual {form}: held-out row remained public"
                )
        for output_path in _PANEL_OUTPUT_PATH_REGISTRY:
            rendered, contributing_count = _matrix_output(
                output_path,
                form,
                row,
                comparisons,
                typed_residual=typed_residual,
                pin_reference=_REAL_PANEL_OBSERVATION_ID,
                archive_expected_total=0,
                catalog=catalog,
                root=tmp_path / form.replace(".", "-") / output_path,
                resolver=resolver,
                monkeypatch=monkeypatch,
                capsys=capsys,
            )
            if contributing_count:
                matrix_failures.append(
                    f"{form}/{output_path}: {contributing_count} contributing rows"
                )
            if output_path == "archive":
                assert contributing_count == 0
            leaked = [sentinel for sentinel in sentinels if sentinel in rendered]
            if leaked:
                matrix_failures.append(
                    f"{form}/{output_path}: held-out values leaked {leaked}"
                )
            if _REAL_PANEL_OBSERVATION_ID in rendered:
                matrix_failures.append(
                    f"{form}/{output_path}: legacy observation id leaked"
                )
            if _REAL_PANEL_EXPERIMENT_ID in rendered:
                matrix_failures.append(
                    f"{form}/{output_path}: legacy experiment id leaked"
                )
            if _REAL_PANEL_RECORD_ID in rendered:
                matrix_failures.append(
                    f"{form}/{output_path}: bare legacy observation id leaked"
                )
            if "demaria-1973-this-work-kems" in rendered:
                matrix_failures.append(
                    f"{form}/{output_path}: bare legacy experiment id leaked"
                )
            if _REAL_PANEL_SOURCE in rendered:
                matrix_failures.append(
                    f"{form}/{output_path}: held-out source id leaked"
                )
            if _REAL_PANEL_SERIES_POINT_ID in rendered:
                matrix_failures.append(
                    f"{form}/{output_path}: held-out series-point id leaked"
                )
            if output_path in {"pin_failures", "check_compilation_pin_sidecar"}:
                if "janaf::" in rendered:
                    matrix_failures.append(
                        f"{form}/{output_path}: unresolved public-looking pin key leaked"
                    )
    control = _row(
        public_observation.source_id,
        ambiguous_catalog_key,
        value=_MATRIX_RESIDUAL,
    )
    control["candidate_observation"]["value"] = {
        "kind": "point",
        "point": _MATRIX_PREDICTION,
    }
    control["source_relation"] = "independent"
    control["score_eligible"] = True
    control["candidate_request"]["quantity"] = "delta_fG"
    control["numeric"]["decision_band"] = {
        "unit": "dimensionless",
        "value": "0.271829",
        "rule": "identity matrix public control",
    }
    control["numeric"]["unit"] = "dimensionless"
    control_resolver = _build_identity_resolver(
        catalog, identity_index=identity_index
    )
    exact_id_row = {"reference": ambiguous_catalog_key}
    assert control_resolver.source_class(exact_id_row) == "public"
    control_outputs = []
    for output_path in _PANEL_OUTPUT_PATH_REGISTRY:
        control_row = dict(control)
        control_row["key"] = (
            f"{ambiguous_catalog_key}::delta_fG::thermochemistry::"
            "internal-analytical"
        )
        rendered, count = _matrix_output(
            output_path,
            "public-control",
            control_row,
            (),
            root=tmp_path / "public-control" / output_path,
            catalog=catalog,
            archive_expected_total=1,
            resolver=control_resolver,
            monkeypatch=monkeypatch,
            capsys=capsys,
        )
        if output_path == "archive":
            assert count == 1
        if output_path in {
            "score-report.md",
            "score-summary.json",
            "leaderboard.csv",
            "streamed-scoring",
            "direct-scoring",
            "leaderboard-group",
            "leaderboard-rows",
            "archive",
        }:
            assert count == 1
        control_outputs.append(rendered)
    control_bytes = "\n".join(control_outputs)
    assert _MATRIX_RESIDUAL in control_bytes
    assert _MATRIX_PREDICTION in control_bytes
    assert not matrix_failures, "\n".join(matrix_failures)


def test_identity_resolver_keeps_heldout_source_for_shared_observation_ids() -> None:
    source = "kems-023-demaria-1973"
    row = {"candidate_observation": {"experiment_id": "shared-experiment-id"}}
    observations = {
        "heldout-observation": {
            "source_id": source,
            "experiment_id": "shared-experiment-id",
        },
        "public-observation": {
            "source_id": "public-source",
            "experiment_id": "shared-experiment-id",
        },
    }

    resolver = _build_identity_resolver(
        observations,
        identity_index=_observation_source_index(observations),
        registry_check=False,
    )
    public_rows, held_out_rows = partition_panel_rows((row,), resolver=resolver)

    assert public_rows == ()
    assert held_out_rows == (row,)


def test_store_point_id_parser_indexes_record_aliases_and_unresolved_counts(
    fresh_default_panel_identity_resolver,
) -> None:
    from simulator.battery.reality_panel import reality_panel_markdown_lines
    from simulator.battery.stable_ids import (
        AmbiguousSeriesPointId,
        parse_series_point_id,
    )

    source_id = "synthetic-independent-source"
    record_id = "synthetic-independent-record"
    stored_id = (
        f"{source_id}::{record_id}::T=1400.0:row=10017:h=synthetic-hash"
    )
    parsed = parse_series_point_id(stored_id)
    assert isinstance(parsed, AmbiguousSeriesPointId)
    has_expected_catalog_parse = any(
        candidate
        == (
        source_id,
        record_id,
        "1400.0",
        "10017",
        "synthetic-hash",
        )
        for candidate in parsed.candidates
    )
    assert has_expected_catalog_parse
    catalog = {
        stored_id: SimpleNamespace(
            source_id=source_id,
            observation_id=stored_id,
            experiment_id="synthetic-independent-work::experiment::one",
            locator=None,
            provenance=None,
        )
    }
    identity_index = _observation_source_index(catalog)
    resolver = _build_identity_resolver(
        catalog, identity_index=identity_index, registry_check=False
    )
    assert resolver.source_ids({"reference": record_id}) == (source_id,)
    unresolved = {
        "reference": "opaque-comparison-key-only",
        "key": "opaque-comparison-key-only",
        "numeric": {"value": _MATRIX_RESIDUAL},
    }
    empty_resolver = _build_identity_resolver(
        {}, identity_index={}, registry_check=False
    )
    assert partition_panel_rows(
        (unresolved,), resolver=empty_resolver, catalog=empty_resolver.observations
    ) == (
        (),
        (unresolved,),
    )
    panel = reality_panel_report_payloads(
        (unresolved,), resolver=empty_resolver, engines=()
    )
    assert panel is not None
    assert panel["unresolved_counts"] == {"catalog_identity_not_found": 1}
    rendered = "\n".join(reality_panel_markdown_lines(panel))
    assert "catalog_identity_not_found: 1" in rendered
    assert "opaque-comparison-key-only" not in rendered


def test_committed_independent_registry_covers_each_panel_source(
    fresh_default_panel_identity_resolver,
) -> None:
    from simulator.battery.reality_panel import (
        _independent_identity_registry,
        _load_reality_panel_observation_index,
        load_reality_panel,
    )

    independent_sources = {
        source.source_id
        for source in load_reality_panel()
        if source.exposure_class == "independent"
    }
    registry = _independent_identity_registry()
    _, identity_index = _load_reality_panel_observation_index(
        leaderboard_module.ROOT, tuple(sorted(independent_sources))
    )
    covered_sources = {
        source_id
        for identity, source_ids in identity_index.items()
        if identity in registry
        for source_id in source_ids
        if source_id in independent_sources
    }
    assert len(registry) > 0
    assert len(covered_sources) == len(independent_sources)


def test_fresh_comparison_bundle_resolves_ambiguous_independent_link(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import compilation_tier, migrate, pins, reality_panel

    source_id = "synthetic-independent-source"
    stored_id = (
        "synthetic-independent-source::synthetic-record::"
        "T=1800:row=1:h=synthetic-hash"
    )
    comparison_id = (
        "synthetic-independent-source::synthetic-record::"
        "T=1900:row=1:h=synthetic-hash"
    )
    opaque_key = "synthetic-opaque-comparison"
    observation = SimpleNamespace(
        source_id=source_id,
        observation_id=stored_id,
        experiment_id="synthetic-independent-work::experiment::one",
        locator=None,
        provenance=None,
    )
    diagnosis_source = "synthetic-diagnosis-source"
    diagnosis_observation = SimpleNamespace(
        source_id=diagnosis_source,
        observation_id="synthetic-diagnosis-observation",
        experiment_id="synthetic-diagnosis-work::experiment::one",
        locator=None,
        provenance=None,
    )
    loaded_source_sets = []

    def load_catalog(_root, *, sources=None):
        loaded_source_sets.append(sources)
        if sources is not None:
            return {stored_id: observation}
        return {
            stored_id: observation,
            diagnosis_observation.observation_id: diagnosis_observation,
        }

    comparison = {"reference_id": comparison_id, "comparison_key": opaque_key}
    monkeypatch.setattr(migrate, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(migrate, "load_aliases", lambda _path=None: {})
    monkeypatch.setattr(
        reality_panel,
        "_load_reality_panel_observation_catalog",
        load_catalog,
    )
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                source_id, "independent", "synthetic fixture"
            ),
            reality_panel.RealityPanelSource(
                diagnosis_source,
                "diagnosis-exposed",
                "synthetic fixture",
            ),
        ),
    )
    monkeypatch.setattr(
        compilation_tier,
        "_load_battery_compilation_comparisons",
        lambda _path: (comparison,),
    )
    monkeypatch.setattr(
        pins,
        "load_pins",
        lambda _path=None: {"pin_band_records": (), "key_map": {}},
    )
    reality_panel._independent_identity_registry.cache_clear()
    try:
        registry = reality_panel._independent_identity_registry()
    finally:
        reality_panel._independent_identity_registry.cache_clear()

    assert stored_id in registry
    assert opaque_key in registry
    assert loaded_source_sets == [(source_id,)]
    identity_inputs = reality_panel._build_reality_panel_identity_inputs(
        {stored_id: observation},
        catalog={stored_id: observation},
        comparison_rows=(comparison,),
        identity_index=reality_panel._observation_source_index(
            {stored_id: observation}
        ),
    )
    assert identity_inputs.resolver.source_class(
        {"comparison_key": opaque_key}
    ) == "held-out"


def test_series_point_parser_accepts_source_stripped_forms_from_real_catalog() -> None:
    from simulator.battery.stable_ids import (
        AmbiguousSeriesPointId,
        parse_series_point_id,
    )

    catalog, _identity_index = _load_reality_panel_observation_index(
        leaderboard_module.ROOT, sources=(_REAL_PANEL_SOURCE,)
    )
    parsed_count = 0
    row_hash_count = 0
    for observation in catalog.values():
        if "::T=" not in observation.observation_id:
            continue
        point = parse_series_point_id(observation.observation_id)
        assert point is not None
        candidates = point.candidates if isinstance(point, AmbiguousSeriesPointId) else (point,)
        source_parts = tuple(
            candidate for candidate in candidates if candidate[0] == observation.source_id
        )
        assert source_parts or candidates[0][0] == ""
        source, record, temperature, row, digest = source_parts[0] if source_parts else candidates[0]
        stripped = (
            observation.observation_id.removeprefix(f"{source}::")
            if source
            else observation.observation_id
        )
        stripped_point = parse_series_point_id(stripped)
        assert stripped_point is not None
        stripped_candidates = (
            stripped_point.candidates
            if isinstance(stripped_point, AmbiguousSeriesPointId)
            else (stripped_point,)
        )
        has_source_stripped_parse = any(
            candidate == ("", record, temperature, row, digest)
            for candidate in stripped_candidates
        )
        assert has_source_stripped_parse
        if row and digest:
            source_prefix = f"{source}::" if source else ""
            stored_id = (
                f"{source_prefix}{record}::T={temperature}:row={row}:h={digest}"
            )
            has_appended_temperature = (
                score_module.residual_key_slots(
                    f"{stored_id}:T=1900::p_partial::vapour::internal-analytical"
                )[3]
                == Decimal("1900")
            )
            assert has_appended_temperature
            row_hash_count += 1
        parsed_count += 1
    assert parsed_count > 0
    assert row_hash_count > 0
    assert (
        score_module.residual_key_slots(
            f"{_REAL_PANEL_OBSERVATION_ID}::p_partial::vapour::internal-analytical"
        )[3]
        is None
    )
def test_full_catalog_withholds_unresolvable_status_and_comparison_rows(
    monkeypatch,
) -> None:
    from simulator.battery import reality_panel
    from simulator.battery.score import status_diff_rows
    from simulator.battery.score_report_data import nasa9_fit_comparison_report_data

    catalog = {
        "synthetic-catalog-observation": SimpleNamespace(
            source_id="synthetic-catalog-source",
            observation_id="synthetic-catalog-observation",
            experiment_id="synthetic-catalog-work::experiment::one",
            locator=None,
            provenance=None,
        )
    }
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    identity_index = _observation_source_index(catalog)
    legacy_status = {"key": "synthetic-legacy-status", "status": "match"}
    opaque_comparison = {
        "comparison_key": "synthetic-opaque-comparison",
        "comparison_channel": "nasa9_fit:synthetic-engine",
        "quantity": "synthetic-quantity",
        "status": "match",
        "value": "synthetic-value",
    }
    resolver = _build_identity_resolver(
        catalog,
        comparison_rows=(opaque_comparison,),
        identity_index=identity_index,
    )

    public_status, withheld_status = partition_panel_rows(
        (legacy_status,), resolver=resolver, catalog=catalog
    )
    assert public_status == ()
    assert withheld_status == (legacy_status,)
    diffs, unmapped = status_diff_rows(
        old_rows=public_status,
        new_rows=(),
        key_map={"synthetic-legacy-status": "synthetic-current-status"},
    )
    assert not diffs and not unmapped

    public_comparisons, withheld_comparisons = partition_panel_rows(
        (opaque_comparison,), resolver=resolver, catalog=catalog
    )
    assert public_comparisons == ()
    assert withheld_comparisons == (opaque_comparison,)
    report = nasa9_fit_comparison_report_data(public_comparisons)
    assert not report.counts and not report.refusals


def test_legacy_typed_refusal_stays_refused_in_count_only_fit_report(
    monkeypatch,
) -> None:
    from simulator.battery import reality_panel
    from simulator.battery.score_report_data import nasa9_fit_comparison_report_data

    public_source = "synthetic-public-source"
    public_id = "synthetic-public-observation"
    catalog = {
        public_id: SimpleNamespace(
            source_id=public_source,
            observation_id=public_id,
            experiment_id="synthetic-public-work::experiment::one",
            locator=None,
            provenance=None,
        )
    }
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                public_source, "diagnosis-exposed", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    resolver = reality_panel._build_identity_resolver(
        catalog, identity_index={public_id: (public_source,)}
    )
    row = {
        "comparison_key": "synthetic-opaque-comparison",
        "comparison_channel": "nasa9_fit:synthetic-engine",
        "quantity": "delta_fG",
        "status": "typed_refusal",
        "value": None,
        "refusal_reason": "unsupported",
        "refusal_detail": {"reason": "fit-unavailable"},
    }

    aggregate = reality_panel._nasa9_fit_aggregate_rows((row,), resolver)
    report = nasa9_fit_comparison_report_data(aggregate)

    assert aggregate == (
        {
            "comparison_channel": "nasa9_fit:synthetic-engine",
            "quantity": "delta_fG",
            "outcome": "refused",
            "refusal_reason": "unsupported",
        },
    )
    assert report.counts == (("synthetic-engine", "delta_fG", 1, 0, 0, 1),)
    assert report.refusals == (
        (
            "synthetic-engine",
            "delta_fG",
            "unsupported",
            "{}",
            1,
        ),
    )


def test_count_only_fit_outcome_requires_a_finite_value(monkeypatch) -> None:
    from simulator.battery import reality_panel
    from simulator.battery.score_report_data import nasa9_fit_comparison_report_data

    public_source = "synthetic-public-source"
    public_id = "synthetic-public-observation"
    catalog = {
        public_id: SimpleNamespace(
            source_id=public_source,
            observation_id=public_id,
            experiment_id="synthetic-public-work::experiment::one",
            locator=None,
            provenance=None,
        )
    }
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                public_source, "diagnosis-exposed", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    resolver = reality_panel._build_identity_resolver(
        catalog, identity_index={public_id: (public_source,)}
    )
    rows = (
        {
            "comparison_key": "opaque-match-without-value",
            "comparison_channel": "nasa9_fit:synthetic-engine",
            "quantity": "delta_fG",
            "status": "match",
        },
        {
            "comparison_key": "opaque-match-with-value",
            "comparison_channel": "nasa9_fit:synthetic-engine",
            "quantity": "delta_fG",
            "status": "match",
            "value": "1.25",
        },
        {
            "comparison_key": "opaque-row-without-outcome",
            "comparison_channel": "nasa9_fit:synthetic-engine",
            "quantity": "delta_fG",
        },
    )

    aggregate = reality_panel._nasa9_fit_aggregate_rows(rows, resolver)
    report = nasa9_fit_comparison_report_data(aggregate)

    assert aggregate == (
        {
            "comparison_channel": "nasa9_fit:synthetic-engine",
            "quantity": "delta_fG",
            "outcome": "refused",
            "refusal_reason": "not_probed",
        },
        {
            "comparison_channel": "nasa9_fit:synthetic-engine",
            "quantity": "delta_fG",
            "outcome": "match",
        },
        {
            "comparison_channel": "nasa9_fit:synthetic-engine",
            "quantity": "delta_fG",
            "outcome": "refused",
            "refusal_reason": "not_probed",
        },
    )
    assert report.counts == (("synthetic-engine", "delta_fG", 3, 1, 0, 2),)
    assert report.refusals == (
        ("synthetic-engine", "delta_fG", "not_probed", "{}", 2),
    )


@pytest.mark.parametrize(
    ("row_shape", "raw_status", "has_value", "has_refusal_reason"),
    [
        (row_shape, raw_status, has_value, has_refusal_reason)
        for row_shape in ("full", "count-only", "projected-full")
        for raw_status in ("match", "excluded", "refused", "unknown-status")
        for has_value in (False, True)
        for has_refusal_reason in (False, True)
    ],
)
def test_nasa9_outcome_invariant_survives_sidecar_and_report_only(
    tmp_path: Path,
    monkeypatch,
    row_shape: str,
    raw_status: str,
    has_value: bool,
    has_refusal_reason: bool,
) -> None:
    from simulator.battery import reality_panel

    root = tmp_path
    battery = root / "data" / "battery"
    battery.mkdir(parents=True)
    public_id = "synthetic-r36-public-observation"
    unresolvable_id = "synthetic-r36-unresolvable-observation"
    public_source = "synthetic-r36-public-source"
    context = ScoreContext(
        {},
        {},
        {
            public_id: SimpleNamespace(
                source_id=public_source,
                observation_id=public_id,
                experiment_id="synthetic-r35-public-work::experiment::one",
                locator=None,
                provenance=None,
            )
        },
        root=root,
    )
    stamp = {
        "kind": "battery_store_stamp",
        "residual_format": 2,
        "revision": "synthetic-r36",
        "rows_in": 0,
        "observations": 1,
        "works": 0,
        "experiments": 0,
        "queue": 0,
        "hard_issues": 0,
    }
    count_only_input = row_shape == "count-only" and not has_value
    raw_status_field = "outcome" if row_shape == "count-only" else "status"
    row: dict[str, object] = {
        "comparison_channel": "nasa9_fit:synthetic-engine",
        "quantity": "delta_fG",
        raw_status_field: raw_status,
    }
    if row_shape == "full" or (row_shape == "count-only" and has_value):
        row["reference_id"] = public_id
        row["comparison_key"] = f"synthetic-r36-comparison-{row_shape}"
    elif row_shape == "projected-full":
        row["reference_id"] = unresolvable_id
        row["comparison_key"] = "synthetic-r36-opaque-comparison"
    if has_value:
        row["value"] = "1.25"
    if has_refusal_reason:
        row["refusal_reason"] = RefusalReason.UNSUPPORTED.value

    # A count-only row cannot carry a value. With a value, the fixture is a
    # full row; projected-full rows are unresolved and must lose their identity.
    if count_only_input:
        if raw_status == ResidualStatus.MATCH.value and not has_refusal_reason:
            expected_status = ResidualStatus.MATCH.value
            expected_reason = None
        elif raw_status == ResidualStatus.EXCLUDED.value and not has_refusal_reason:
            expected_status = ResidualStatus.EXCLUDED.value
            expected_reason = None
        elif raw_status in {"match", "excluded"} and has_refusal_reason:
            expected_status = ResidualStatus.REFUSED.value
            expected_reason = RefusalReason.CONDITIONAL_FIELD.value
        elif raw_status == ResidualStatus.REFUSED.value:
            expected_status = ResidualStatus.REFUSED.value
            expected_reason = (
                RefusalReason.UNSUPPORTED.value
                if has_refusal_reason
                else RefusalReason.NOT_PROBED.value
            )
        else:
            expected_status = ResidualStatus.REFUSED.value
            expected_reason = (
                RefusalReason.UNSUPPORTED.value
                if has_refusal_reason
                else RefusalReason.NOT_PROBED.value
            )
    elif raw_status == ResidualStatus.EXCLUDED.value:
        if has_value or has_refusal_reason:
            expected_status = ResidualStatus.REFUSED.value
            expected_reason = RefusalReason.CONDITIONAL_FIELD.value
        else:
            expected_status = ResidualStatus.EXCLUDED.value
            expected_reason = None
    elif raw_status == ResidualStatus.MATCH.value and has_value:
        expected_status = ResidualStatus.MATCH.value
        expected_reason = None
    else:
        expected_status = ResidualStatus.REFUSED.value
        expected_reason = (
            RefusalReason.UNSUPPORTED.value
            if has_refusal_reason
            else RefusalReason.NOT_PROBED.value
        )

    monkeypatch.setattr(scorer_cli, "load_score_context", lambda _root=None, *, sources=None: context)
    monkeypatch.setattr(scorer_cli, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(scorer_cli, "load_residuals_stamp", lambda _path: stamp)
    monkeypatch.setattr(
        scorer_cli, "emit_store_stamp_mismatch_warning", lambda *_args: None
    )
    monkeypatch.setattr(scorer_cli, "load_legacy_score_rows", lambda _root=None: ())
    monkeypatch.setattr(scorer_cli, "status_diff_rows", lambda **_kwargs: ([], []))
    monkeypatch.setattr(
        scorer_cli,
        "_scoring_output_directory",
        lambda path, *_args, **_kwargs: path / "data" / "battery",
    )
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )

    def write_comparison_fixture(_context, path: Path, **_kwargs) -> int:
        path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        return 1

    def score_empty_ledger(_context, path: Path, **_kwargs):
        path.with_name(path.name + ".partial").write_text(
            json.dumps(stamp) + "\n", encoding="utf-8"
        )
        metadata = SimpleNamespace(
            aggregate=SimpleNamespace(count=0, scored_count=0, reality_panel=None),
            held_out_panel_rows=(),
            shard_failures=(),
            selected_reference_count=0,
            engine_cache_counters={},
            engine_cache_runtime_identities={},
        )
        return 0, metadata

    monkeypatch.setattr(
        scorer_cli, "_write_compilation_comparisons_jsonl", write_comparison_fixture
    )
    monkeypatch.setattr(scorer_cli, "_score_store_to_jsonl", score_empty_ledger)
    monkeypatch.setattr(
        scorer_cli,
        "_render_score_report_from_payloads_legacy",
        lambda *_args, **_kwargs: "",
    )
    monkeypatch.setattr(
        scorer_cli,
        "_render_score_report_from_public_payloads",
        lambda *_args, **_kwargs: "",
    )

    def write_empty_summary(_aggregate, path: Path, **_kwargs) -> None:
        path.write_text('{"records": []}\n', encoding="utf-8")

    monkeypatch.setattr(
        scorer_cli,
        "_write_headline_summary_from_accumulator_json",
        write_empty_summary,
    )
    monkeypatch.setattr(
        scorer_cli, "_attach_engine_cache_summary", lambda *_args, **_kwargs: None
    )

    args = ["--root", str(root), "--engines", Engine.INTERNAL_ANALYTICAL.value]
    assert scorer_cli.main(args) == 0

    sidecar = battery / "compilation-comparisons.jsonl"
    saved_rows = tuple(
        json.loads(line)
        for line in sidecar.read_text(encoding="utf-8").splitlines()
        if line
    )
    assert len(saved_rows) == 1
    saved = saved_rows[0]
    saved_status = saved.get("status", saved.get("outcome"))
    assert saved_status == expected_status
    if expected_status == ResidualStatus.EXCLUDED.value:
        assert "value" not in saved
        assert "refusal_reason" not in saved
    if expected_status == ResidualStatus.REFUSED.value:
        assert RefusalReason(str(saved["refusal_reason"]))
        assert "value" not in saved
    if expected_reason is None:
        assert "refusal_reason" not in saved
    else:
        assert saved["refusal_reason"] == expected_reason
    if row_shape == "projected-full":
        assert "reference_id" not in saved
        assert "comparison_key" not in saved
        assert "value" not in saved
        assert saved.get("outcome") == expected_status

    report_path = battery / "score-report.md"
    normal_report = report_path.read_text(encoding="utf-8")
    assert scorer_cli.main([*args, "--report-only"]) == 0
    report_only = report_path.read_text(encoding="utf-8")
    expected_counts = (
        1,
        int(expected_status == ResidualStatus.MATCH.value),
        int(expected_status == ResidualStatus.EXCLUDED.value),
        int(expected_status == ResidualStatus.REFUSED.value),
    )
    expected_line = (
        "| synthetic-engine | delta_fG | "
        + " | ".join(str(count) for count in expected_counts)
        + " |"
    )
    assert expected_line in normal_report
    assert expected_line in report_only
    if (
        count_only_input
        and raw_status == ResidualStatus.MATCH.value
        and not has_refusal_reason
    ):
        assert expected_counts == (1, 1, 0, 0)
        assert expected_counts[1] > 0 and expected_counts[3] == 0


def test_public_candidate_source_does_not_resolve_sibling_candidate_id(
    monkeypatch,
) -> None:
    from simulator.battery import reality_panel

    public_source = "synthetic-public-catalog-source"
    public_observation_id = "synthetic-public-catalog-observation"
    catalog = {
        public_observation_id: SimpleNamespace(
            source_id=public_source,
            observation_id=public_observation_id,
            experiment_id="synthetic-public-catalog-work::experiment::one",
            locator=None,
            provenance=None,
        )
    }
    identity_index = _observation_source_index(catalog)
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    row = {
        "candidate_observation": {
            "source_id": public_source,
            "observation_id": "synthetic-unresolvable-candidate",
        }
    }
    resolver = _build_identity_resolver(catalog, identity_index=identity_index)
    public_rows, withheld_rows = partition_panel_rows(
        (row,), resolver=resolver, catalog=catalog
    )
    assert resolver.source_class(row) == "unresolvable"
    assert public_rows == ()
    assert withheld_rows == (row,)


def test_engine_candidate_id_resolves_only_through_catalog_provenance(
    monkeypatch,
) -> None:
    from simulator.battery import migrate, reality_panel

    source_id = "synthetic-public-source"
    reference = "synthetic-public-observation"
    independent_source = "synthetic-independent-source"
    independent_reference = "synthetic-independent-observation"
    catalog = {
        reference: SimpleNamespace(
            source_id=source_id,
            observation_id=reference,
            experiment_id="synthetic-public-work::experiment::one",
            locator=None,
            provenance=None,
        ),
        independent_reference: SimpleNamespace(
            source_id=independent_source,
            observation_id=independent_reference,
            experiment_id="synthetic-independent-work::experiment::one",
            locator=None,
            provenance=None,
        ),
    }
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                source_id, "diagnosis-exposed", "synthetic fixture"
            ),
            reality_panel.RealityPanelSource(
                independent_source, "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(migrate, "load_aliases", lambda _path=None: {})
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    identity_index = reality_panel._observation_source_index(catalog)
    resolver = reality_panel._build_identity_resolver(
        catalog, identity_index=identity_index
    )
    candidate = f"engine:synthetic-engine:{reference}"
    row = {
        "candidate": candidate,
        "candidate_observation": {"observation_id": candidate},
    }

    assert resolver.source_class(row) == "public"
    assert resolver.source_id(row) == source_id
    assert resolver.source_class({"candidate": "engine:synthetic-engine:unknown"}) == (
        "unresolvable"
    )
    independent_candidate = f"engine:synthetic-engine:{independent_reference}"
    candidate_only_row = {
        "candidate": independent_candidate,
        "candidate_observation": {"observation_id": independent_candidate},
    }
    assert resolver.source_class(candidate_only_row) == "held-out"
    assert resolver.source_id(candidate_only_row) == independent_source


def test_candidate_identity_does_not_poison_reference_classification(
    monkeypatch,
) -> None:
    from simulator.battery import reality_panel

    public_source = "synthetic-public-source"
    independent_source = "synthetic-independent-source"
    public_id = "synthetic-public-reference"
    independent_id = "synthetic-independent-reference"
    catalog = {
        public_id: SimpleNamespace(
            source_id=public_source,
            observation_id=public_id,
            experiment_id="synthetic-public-work::experiment::one",
            locator=None,
            provenance=None,
        ),
        independent_id: SimpleNamespace(
            source_id=independent_source,
            observation_id=independent_id,
            experiment_id="synthetic-independent-work::experiment::one",
            locator=None,
            provenance=None,
        ),
    }
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                independent_source, "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    resolver = _build_identity_resolver(
        catalog, identity_index=_observation_source_index(catalog)
    )
    monkeypatch.setattr(
        leaderboard_module,
        "_default_panel_identity_resolver",
        lambda **_kwargs: resolver,
    )

    public_row = _row(public_source, public_id)
    public_row["candidate"] = "engine:synthetic-engine:absent-candidate"
    public_rows, withheld_rows = partition_panel_rows(
        (public_row,), resolver=resolver, catalog=catalog
    )
    assert resolver.source_class(public_row) == "public"
    assert public_rows == (public_row,)
    assert withheld_rows == ()
    result = leaderboard((public_row,), feedstock="all", catalog=catalog)
    assert result["total"] == 1

    held_out_row = {
        "reference": independent_id,
        "candidate": f"engine:synthetic-engine:{public_id}",
    }
    public_rows, withheld_rows = partition_panel_rows(
        (held_out_row,), resolver=resolver, catalog=catalog
    )
    assert resolver.source_class(held_out_row) == "held-out"
    assert public_rows == ()
    assert withheld_rows == (held_out_row,)


def test_fresh_comparison_bundle_is_shared_by_measured_and_main_cli(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from scripts import battery_score
    from simulator.battery import migrate, reality_panel, score as score_module
    from simulator.battery.enums import RefusalReason

    public_source = "synthetic-public-source"
    independent_source = "synthetic-independent-source"
    public_id = "synthetic-public-observation"
    independent_id = "synthetic-independent-observation"
    public_work = F.work(public_source)
    independent_work = F.work(independent_source)
    public_experiment = F.tabulation_experiment(
        "synthetic-public-experiment", work_id=public_source
    )
    independent_experiment = F.tabulation_experiment(
        "synthetic-independent-experiment", work_id=independent_source
    )
    catalog = {
        public_id: F.observation(
            public_id,
            public_experiment.experiment_id,
            F.psat_identity("Na"),
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id=public_source,
        ),
        independent_id: F.observation(
            independent_id,
            independent_experiment.experiment_id,
            F.psat_identity("Na"),
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id=independent_source,
        ),
    }
    context = ScoreContext(
        {public_source: public_work, independent_source: independent_work},
        {
            public_experiment.experiment_id: public_experiment,
            independent_experiment.experiment_id: independent_experiment,
        },
        catalog,
        root=tmp_path,
    )
    comparison_key = "alias-source::point::T=1800:row=1:h=x"
    comparison = {
        "reference_id": independent_id,
        "comparison_key": comparison_key,
        "comparison_channel": "nasa9_fit:internal-analytical",
    }
    excluded_key = (
        f"{public_id}::{Quantity.DELTA_FG.value}::{Rail.THERMOCHEMISTRY.value}::"
        f"{Engine.INTERNAL_ANALYTICAL.value}"
    )
    excluded_comparison = {
        "reference_id": public_id,
        "comparison_key": excluded_key,
        "comparison_channel": "nasa9_fit:internal-analytical",
        "quantity": Quantity.DELTA_FG.value,
        "status": ResidualStatus.EXCLUDED.value,
    }
    excluded_with_value_key = "synthetic-excluded-with-value"
    excluded_with_value = {
        "reference_id": public_id,
        "comparison_key": excluded_with_value_key,
        "comparison_channel": "nasa9_fit:internal-analytical",
        "quantity": Quantity.DELTA_FG.value,
        "status": ResidualStatus.EXCLUDED.value,
        "value": "1.75",
    }
    excluded_with_reason_key = "synthetic-excluded-with-refusal-reason"
    excluded_with_reason = {
        "reference_id": public_id,
        "comparison_key": excluded_with_reason_key,
        "comparison_channel": "nasa9_fit:internal-analytical",
        "quantity": Quantity.DELTA_FG.value,
        "status": ResidualStatus.EXCLUDED.value,
        "refusal_reason": RefusalReason.UNSUPPORTED.value,
    }
    refusal_sentinel_label = "SYNTHETIC-REFUSAL-SOURCE-LABEL"
    refusal_sentinel_number = "987654.321098"
    unresolved_refusal = {
        "comparison_channel": "nasa9_fit:internal-analytical",
        "quantity": "delta_fG",
        "status": "refused",
        "value": None,
        "refusal_reason": RefusalReason.UNSUPPORTED.value,
        "refusal_detail": {
            "source_label": refusal_sentinel_label,
            "numeric_input": refusal_sentinel_number,
        },
    }
    unresolved_numeric = {
        "comparison_key": "synthetic-opaque-numeric-comparison",
        "comparison_channel": "nasa9_fit:internal-analytical",
        "quantity": "delta_fG",
        "status": "match",
        "value": "1.25",
    }
    fit_unavailable_refusal = {
        "comparison_key": "synthetic-opaque-fit-unavailable",
        "comparison_channel": "nasa9_fit:internal-analytical",
        "quantity": "delta_fG",
        "status": "refused",
        "value": None,
        "refusal_reason": RefusalReason.UNSUPPORTED.value,
        "refusal_detail": {"reason": "fit-unavailable"},
    }
    comparison_rows = (
        comparison,
        unresolved_numeric,
        fit_unavailable_refusal,
        unresolved_refusal,
        excluded_comparison,
        excluded_with_value,
        excluded_with_reason,
    )
    stamp = {
        "kind": "battery_store_stamp",
        "residual_format": 2,
        "revision": "fixture",
        "rows_in": 0,
        "observations": 0,
        "works": 0,
        "experiments": 0,
        "queue": 0,
        "hard_issues": 0,
    }
    battery = tmp_path / "data" / "battery"
    battery.mkdir(parents=True)
    (battery / "migration-report.md").write_text("fixture\n", encoding="utf-8")
    pins = (
        PinBandRecord(
            key=excluded_key,
            expected_outcome=ResidualStatus.EXCLUDED.value,
            evidence="synthetic definitional exclusion",
            centre=Decimal("1"),
            metric_operation=MetricOperation.ABSOLUTE.value,
            metric_unit="dimensionless",
            pin_band_value=Decimal("0.1"),
            pin_band_unit="dimensionless",
        ),
        PinBandRecord(
            key=excluded_key,
            expected_outcome=ResidualStatus.MATCH.value,
            evidence="synthetic numeric expectation",
            centre=Decimal("1"),
            metric_operation=MetricOperation.ABSOLUTE.value,
            metric_unit="dimensionless",
            pin_band_value=Decimal("0.1"),
            pin_band_unit="dimensionless",
        ),
    )
    pins_path = battery / "pins.yaml"
    pins_path.write_text(
        json.dumps({"pin_band_records": [pin_to_plain(pin) for pin in pins]}),
        encoding="utf-8",
    )
    import subprocess

    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "data"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--quiet",
            "-m",
            "fixture store",
        ],
        check=True,
    )
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                public_source, "diagnosis-exposed", "synthetic fixture"
            ),
            reality_panel.RealityPanelSource(
                independent_source, "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    monkeypatch.setattr(migrate, "load_aliases", lambda _path=None: {})
    monkeypatch.setattr(score_module, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(battery_score, "derive_store_stamp", lambda _root=None: stamp)

    def write_comparisons(_context, path, **_kwargs):
        path.write_text(
            "".join(json.dumps(row) + "\n" for row in comparison_rows),
            encoding="utf-8",
        )
        return len(comparison_rows)

    monkeypatch.setattr(
        battery_score,
        "_write_compilation_comparisons_jsonl",
        write_comparisons,
    )
    monkeypatch.setattr(battery_score, "_observation_store_hash", lambda _root: "fixture")
    monkeypatch.setattr(battery_score, "measured_engine_rail_records", lambda *_a, **_k: ())
    monkeypatch.setattr(battery_score, "_engine_cache_summary", lambda *_a, **_k: {})
    monkeypatch.setattr(battery_score, "_replace_history_revision", lambda *_a, **_k: None)

    def write_synthetic_score(_context, *, _stream=None, engines=None, **_kwargs):
        _stream.append_payload_line(
            json.dumps(
                {
                    "key": comparison_key,
                    "reference": comparison_key,
                    "status": ResidualStatus.REFUSED.value,
                    "candidate_request": {"engine": Engine.INTERNAL_ANALYTICAL.value},
                }
            ).encode("utf-8")
        )
        _stream.append_payload_line(
            json.dumps(
                {
                    "key": excluded_key,
                    "reference": public_id,
                    "rail": Rail.THERMOCHEMISTRY.value,
                    "status": ResidualStatus.EXCLUDED.value,
                    "candidate_request": {
                        "quantity": Quantity.DELTA_FG.value,
                        "engine": Engine.INTERNAL_ANALYTICAL.value,
                    },
                }
            ).encode("utf-8")
        )
        _stream.finalize(context=_context, engines=engines)

    monkeypatch.setattr(
        score_module, "_score_store_with_decisions", write_synthetic_score
    )

    selected_engines = (Engine.INTERNAL_ANALYTICAL,)
    monkeypatch.setattr(battery_score, "load_score_context", lambda _root=None, *, sources=None: context)
    identity_inputs_seen = []
    build_identity_inputs = battery_score._build_reality_panel_identity_inputs

    def capture_identity_inputs(*args, **kwargs):
        identity_inputs = build_identity_inputs(*args, **kwargs)
        identity_inputs_seen.append(identity_inputs)
        return identity_inputs

    monkeypatch.setattr(
        battery_score,
        "_build_reality_panel_identity_inputs",
        capture_identity_inputs,
    )
    assert battery_score.main(
        [
            "--root",
            str(tmp_path),
            "--engines",
            Engine.INTERNAL_ANALYTICAL.value,
            "--measured-headline",
        ]
    ) == 0
    measured_rows = score_module.load_residuals_jsonl(battery / "residuals.jsonl")
    assert not any(row.get("key") == comparison_key for row in measured_rows)
    measured_resolution = identity_inputs_seen[0].resolver.resolve(
        {"key": comparison_key}
    )
    assert (measured_resolution.source_class, measured_resolution.source_id) == (
        "held-out",
        independent_source,
    )

    monkeypatch.setattr(
        battery_score,
        "normalize_species_filters",
        lambda *_args: (),
    )
    monkeypatch.setattr(
        battery_score,
        "_scoring_filter_record",
        lambda **_kwargs: {
            "engines": tuple(engine.value for engine in selected_engines)
        },
    )
    monkeypatch.setattr(battery_score, "_is_subset_run", lambda _filters: False)
    monkeypatch.setattr(
        battery_score,
        "_scoring_output_directory",
        lambda *_args, **_kwargs: battery,
    )
    monkeypatch.setattr(battery_score, "load_residuals_stamp", lambda _path: stamp)
    assert battery_score.main(
        [
            "--root",
            str(tmp_path),
            "--engines",
            Engine.INTERNAL_ANALYTICAL.value,
        ]
    ) == 0
    main_rows = score_module.load_residuals_jsonl(battery / "residuals.jsonl")
    assert not any(row.get("key") == comparison_key for row in main_rows)
    assert len(identity_inputs_seen) == 2
    main_resolution = identity_inputs_seen[1].resolver.resolve(
        {"key": comparison_key}
    )
    assert (main_resolution.source_class, main_resolution.source_id) == (
        measured_resolution.source_class,
        measured_resolution.source_id,
    )

    normal_report = (battery / "score-report.md").read_text(encoding="utf-8")
    normal_summary = (battery / "score-summary.json").read_text(encoding="utf-8")
    comparison_path = battery / "compilation-comparisons.jsonl"
    saved_comparisons = tuple(
        json.loads(line)
        for line in comparison_path.read_text(encoding="utf-8").splitlines()
        if line
    )
    assert saved_comparisons == (
        {
            "comparison_channel": "nasa9_fit:internal-analytical",
            "quantity": "delta_fG",
            "outcome": "match",
        },
        {
            "comparison_channel": "nasa9_fit:internal-analytical",
            "quantity": "delta_fG",
            "outcome": "refused",
            "refusal_reason": RefusalReason.UNSUPPORTED.value,
        },
        {
            "comparison_channel": "nasa9_fit:internal-analytical",
            "quantity": "delta_fG",
            "outcome": "refused",
            "refusal_reason": RefusalReason.UNSUPPORTED.value,
        },
        excluded_comparison,
        {
            "reference_id": public_id,
            "comparison_key": excluded_with_value_key,
            "comparison_channel": "nasa9_fit:internal-analytical",
            "quantity": Quantity.DELTA_FG.value,
            "status": ResidualStatus.REFUSED.value,
            "refusal_reason": RefusalReason.CONDITIONAL_FIELD.value,
        },
        {
            "reference_id": public_id,
            "comparison_key": excluded_with_reason_key,
            "comparison_channel": "nasa9_fit:internal-analytical",
            "quantity": Quantity.DELTA_FG.value,
            "status": ResidualStatus.REFUSED.value,
            "refusal_reason": RefusalReason.CONDITIONAL_FIELD.value,
        },
    )
    excluded_sidecar_row = next(
        row for row in saved_comparisons if row.get("comparison_key") == excluded_key
    )
    assert excluded_sidecar_row["status"] == ResidualStatus.EXCLUDED.value
    assert "refusal_reason" not in excluded_sidecar_row
    assert "value" not in excluded_sidecar_row
    for key in (excluded_with_value_key, excluded_with_reason_key):
        refused_row = next(
            row for row in saved_comparisons if row.get("comparison_key") == key
        )
        assert refused_row["status"] == ResidualStatus.REFUSED.value
        assert refused_row["refusal_reason"] == RefusalReason.CONDITIONAL_FIELD.value
        assert "value" not in refused_row

    assert battery_score.main(
        [
            "--root",
            str(tmp_path),
            "--engines",
            Engine.INTERNAL_ANALYTICAL.value,
            "--report-only",
        ]
    ) == 0
    report_only = (battery / "score-report.md").read_text(encoding="utf-8")
    report_only_summary = json.loads(
        (battery / "score-summary.json").read_text(encoding="utf-8")
    )
    totals_line = "| internal-analytical | delta_fG | 6 | 1 | 1 | 4 |"
    refusal_line = (
        '| internal-analytical | delta_fG | `unsupported` | 2 | `{}` |'
    )
    conditional_field_refusal_line = (
        '| internal-analytical | delta_fG | `conditional_field` | 2 | `{}` |'
    )
    typed_detail_line = (
        '| internal-analytical | delta_fG | `unsupported` | 1 | '
        '`{"reason":"fit-unavailable"}` |'
    )
    assert refusal_line in normal_report
    assert conditional_field_refusal_line in normal_report
    assert typed_detail_line not in normal_report
    assert refusal_line in report_only
    assert conditional_field_refusal_line in report_only
    assert typed_detail_line not in report_only
    assert totals_line in normal_report, "normal report omitted aggregate counts"
    assert totals_line in report_only, "report-only omitted aggregate counts"
    stratum_row = next(
        line.strip()
        for line in report_only.splitlines()
        if line.strip() == totals_line
    )
    stratum_definitional = int(stratum_row.split("|")[5].strip())
    headline_definitional = sum(
        int(row.get("n_definitional") or 0)
        for row in report_only_summary["records"]
    )
    assert stratum_definitional == headline_definitional == 1
    assert "pin_failures=1" in capsys.readouterr().out
    assert not any(
        sentinel in normal_report + report_only + normal_summary
        for sentinel in (refusal_sentinel_label, refusal_sentinel_number)
    )

    from scripts import check_compilation_pin_sidecar as checker

    monkeypatch.setattr(
        checker,
        "_load_reality_panel_observation_index",
        lambda _root, _sources=None: (catalog, reality_panel._observation_source_index(catalog)),
    )
    assert checker.main(
        [
            "--residuals",
            str(battery / "residuals.jsonl"),
            "--sidecar",
            str(comparison_path),
            "--pins",
            str(pins_path),
        ]
    ) == 1
    checker_output = capsys.readouterr().out
    assert "pins_total=1" in checker_output
    assert "unmatched=1" in checker_output
    reloaded_residuals = score_module.load_residuals_jsonl(battery / "residuals.jsonl")
    pin_inputs = {
        "compilation_comparisons": saved_comparisons,
        "observations": catalog,
        "catalog": catalog,
        "resolver": identity_inputs_seen[1].resolver,
    }
    # Pins check the residual path; sidecar and stratum assertions above guard
    # the R32 regression.
    assert pin_failures(reloaded_residuals, pins[:1], **pin_inputs) == []
    numeric_pin_failures = pin_failures(reloaded_residuals, pins[1:], **pin_inputs)
    assert len(numeric_pin_failures) == 1
    assert numeric_pin_failures[0]["key"] == excluded_key
    assert numeric_pin_failures[0]["reason"] == "unexpected_definitional_exclusion"
    assert not any(
        sentinel in checker_output + comparison_path.read_text(encoding="utf-8")
        for sentinel in (refusal_sentinel_label, refusal_sentinel_number)
    )


def test_fresh_comparison_link_resolves_ambiguous_id_for_writers(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import migrate, reality_panel, score as score_module

    public_source = "synthetic-public-source"
    independent_source = "synthetic-independent-source"
    public_id = "synthetic-public-observation"
    independent_id = "synthetic-independent-observation"
    alias_key = "alias-source::point::T=1800:row=1:h=x"
    catalog = {
        public_id: SimpleNamespace(
            source_id=public_source,
            observation_id=public_id,
            experiment_id="synthetic-public-work::experiment::one",
            locator=None,
            provenance=None,
        ),
        independent_id: SimpleNamespace(
            source_id=independent_source,
            observation_id=independent_id,
            experiment_id="synthetic-independent-work::experiment::one",
            locator=None,
            provenance=None,
        ),
    }
    monkeypatch.setattr(migrate, "load_aliases", lambda _path=None: {})
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                public_source, "diagnosis-exposed", "synthetic fixture"
            ),
            reality_panel.RealityPanelSource(
                independent_source, "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    comparison = {
        "reference_id": independent_id,
        "comparison_key": alias_key,
        "comparison_channel": "nasa9_fit:internal-analytical",
    }
    identity_inputs = reality_panel._build_reality_panel_identity_inputs(
        catalog,
        catalog=catalog,
        comparison_rows=(comparison,),
        identity_index=reality_panel._observation_source_index(catalog),
    )
    alias_row = {"key": alias_key}
    assert identity_inputs.resolver.source_class(alias_row) == "held-out"
    assert identity_inputs.resolver.source_id(alias_row) == independent_source

    residual = F.residual(
        key=alias_key,
        reference=alias_key,
        status=ResidualStatus.REFUSED,
    )
    stamp = {
        "kind": "battery_store_stamp",
        "residual_format": 2,
        "revision": "fixture",
        "rows_in": 0,
        "observations": 0,
        "works": 0,
        "experiments": 0,
        "queue": 0,
        "hard_issues": 0,
    }
    monkeypatch.setattr(score_module, "derive_store_stamp", lambda _root=None: stamp)

    from simulator.battery.score_run import _score_store_to_jsonl

    context = ScoreContext({}, {}, catalog, root=tmp_path)

    def write_synthetic_score(_context, *, _stream=None, engines=None, **_kwargs):
        _stream.append_payload_line(
            json.dumps(
                {
                    "key": alias_key,
                    "reference": alias_key,
                    "status": ResidualStatus.REFUSED.value,
                    "candidate_request": {"engine": Engine.INTERNAL_ANALYTICAL.value},
                }
            ).encode("utf-8")
        )
        _stream.finalize(context=_context, engines=engines)

    monkeypatch.setattr(score_module, "_score_store_with_decisions", write_synthetic_score)
    monkeypatch.setattr(engine_cache, "_engine_cache_path_scope_state", lambda: None)
    monkeypatch.setattr(engine_cache, "engine_cache_counters", lambda reset=False: {})
    monkeypatch.setattr(engine_cache, "engine_cache_runtime_identities", lambda *, reset=False: {})
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda *_args: frozenset({alias_key}),
    )
    registry_identity_inputs = reality_panel._build_reality_panel_identity_inputs(
        catalog,
        catalog=catalog,
        comparison_rows=(),
        identity_index=reality_panel._observation_source_index(catalog),
    )
    assert registry_identity_inputs.resolver.source_class(alias_row) == "held-out"
    scorer_path = tmp_path / "scorer-residuals.jsonl"
    _score_store_to_jsonl(
        context,
        scorer_path,
        root=tmp_path,
        catalog=catalog,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        identity_inputs=registry_identity_inputs,
    )
    scorer_rows = tuple(
        json.loads(line)
        for line in scorer_path.with_name(scorer_path.name + ".partial")
        .read_text(encoding="utf-8")
        .splitlines()
        if line and not score_module.is_store_stamp_payload(json.loads(line))
    )
    assert scorer_rows == ()

    stream_path = tmp_path / "streamed.jsonl"
    stream = score_module._ResidualJsonlStream(
        stream_path,
        root=tmp_path,
        store_stamp=stamp,
        identity_inputs=identity_inputs,
    )
    stream.append(residual, None)
    stream.finalize(context=ScoreContext({}, {}, catalog, root=tmp_path), engines=())
    streamed_rows = tuple(
        json.loads(line)
        for line in stream_path.with_name("streamed.jsonl.partial")
        .read_text(encoding="utf-8")
        .splitlines()
        if line
        and not score_module.is_store_stamp_payload(json.loads(line))
    )
    assert streamed_rows == ()


def test_no_catalog_writer_excludes_sidecar_alias_for_independent_observation(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import compilation_tier, migrate, reality_panel

    alias = "synthetic-sidecar-only-alias"
    source_id = "synthetic-independent-source"
    work_id = "synthetic-independent-work"
    observation_id = "synthetic-independent-observation"
    observation = SimpleNamespace(
        source_id=source_id,
        observation_id=observation_id,
        experiment_id=f"{work_id}::experiment::synthetic-experiment",
        locator=None,
        provenance=None,
    )
    monkeypatch.setattr(
        reality_panel,
        "_load_reality_panel_observation_catalog",
        lambda _root, **_kwargs: {observation_id: observation},
    )
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                source_id, "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(migrate, "load_aliases", lambda _path=None: {})
    monkeypatch.setattr(
        "simulator.battery.pins.load_pins",
        lambda _path=None: {"pin_band_records": (), "key_map": {}},
    )
    monkeypatch.setattr(
        compilation_tier,
        "_load_battery_compilation_comparisons",
        lambda _path: (
            {
                "reference_id": observation_id,
                "comparison_key": alias,
                "comparison_channel": "nasa9_fit:synthetic-engine",
            },
        ),
    )
    monkeypatch.setattr(
        score_module,
        "derive_store_stamp",
        lambda _root=None: {
            "kind": "battery_store_stamp",
            "residual_format": 2,
            "revision": "fixture",
            "rows_in": 0,
            "observations": 0,
            "works": 0,
            "experiments": 0,
            "queue": 0,
            "hard_issues": 0,
        },
    )
    reality_panel._independent_identity_registry.cache_clear()
    reality_panel._load_reality_panel_observation_index.cache_clear()
    try:
        residual = F.residual(
            key=alias,
            reference=alias,
            status=ResidualStatus.REFUSED,
        )
        path = tmp_path / "residuals.jsonl"
        write_residuals_jsonl((residual,), {}, path, root=tmp_path)
        rows = tuple(
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line
        )
        assert len(rows) == 1
        assert score_module.is_store_stamp_payload(rows[0])
    finally:
        reality_panel._independent_identity_registry.cache_clear()
        reality_panel._load_reality_panel_observation_index.cache_clear()


def test_registry_alias_sets_independent_exposure_for_source_grouping(
    monkeypatch,
) -> None:
    from simulator.battery import migrate, reality_panel

    independent_source = "synthetic-independent-source"
    diagnosis_source = "synthetic-diagnosis-source"
    alias = "synthetic-independent-work-alias"
    independent_work = "synthetic-independent-work"
    catalog = {
        "synthetic-diagnosis-observation": SimpleNamespace(
            source_id=diagnosis_source,
            observation_id="synthetic-diagnosis-observation",
            experiment_id="synthetic-diagnosis-work::experiment::one",
            locator=None,
            provenance=None,
        ),
        "synthetic-independent-observation": SimpleNamespace(
            source_id=independent_source,
            observation_id="synthetic-independent-observation",
            experiment_id=f"{independent_work}::experiment::one",
            locator=None,
            provenance=None,
        ),
    }
    monkeypatch.setattr(migrate, "load_aliases", lambda _path=None: {alias: independent_work})
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                diagnosis_source, "diagnosis-exposed", "synthetic fixture"
            ),
            reality_panel.RealityPanelSource(
                independent_source, "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda *_args: frozenset({alias}),
    )
    identity_index = reality_panel._observation_source_index(catalog)
    resolver = reality_panel._build_identity_resolver(
        catalog, identity_index=identity_index
    )
    row = {
        "reference": "synthetic-diagnosis-observation",
        "aliases": [alias],
        "key": "synthetic-residual-key",
        "rail": "vapour",
        "status": "refused",
        "candidate_request": {
            "engine": "internal-analytical",
            "quantity": "p_sat",
        },
    }

    assert resolver.source_class(row) == "held-out"
    assert resolver.source_ids(row) == (independent_source, diagnosis_source)
    assert resolver.source_id(row) == independent_source
    assert partition_panel_rows((row,), resolver=resolver) == ((), (row,))
    panel = reality_panel.reality_panel_report_payloads(
        (row,), resolver=resolver, engines=()
    )
    assert panel is not None
    assert panel["classes"]["diagnosis-exposed"]["n_candidates"] == 0
    assert panel["classes"]["independent"]["n_candidates"] == 1
    independent_headlines = [
        headline
        for headline in panel["headline_rows"]
        if headline["exposure_class"] == "independent"
    ]
    assert independent_headlines
    assert all(headline["suppressed"] == "n<3" for headline in independent_headlines)


def test_typed_candidate_is_withheld_by_headline_markdown_and_jsonl(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import reality_panel

    public_source = "synthetic-public-source"
    independent_source = "synthetic-independent-source"
    public_work = F.work("synthetic-public-work")
    independent_work = F.work("synthetic-independent-work")
    public_experiment = F.tabulation_experiment(
        "synthetic-public-work::experiment::public", public_work.work_id
    )
    independent_experiment = F.tabulation_experiment(
        "synthetic-independent-work::experiment::independent",
        independent_work.work_id,
    )
    public_observation = F.observation(
        "synthetic-public-observation",
        public_experiment.experiment_id,
        F.psat_identity("SiO", T_K=Decimal("1800")),
        Decimal("2"),
        source_id=public_source,
    )
    independent_observation = F.observation(
        "synthetic-independent-observation",
        independent_experiment.experiment_id,
        F.psat_identity("SiO", T_K=Decimal("1800")),
        Decimal("3"),
        source_id=independent_source,
    )
    observations = {
        public_observation.observation_id: public_observation,
        independent_observation.observation_id: independent_observation,
    }
    context = ScoreContext(
        {
            public_work.work_id: public_work,
            independent_work.work_id: independent_work,
        },
        {
            public_experiment.experiment_id: public_experiment,
            independent_experiment.experiment_id: independent_experiment,
        },
        observations,
        root=tmp_path,
    )
    residual = F.residual(
        key="synthetic-public-observation::p_sat::vapour::internal-analytical",
        reference=public_observation.observation_id,
        candidate=independent_observation.observation_id,
        status=ResidualStatus.MATCH,
        rail=Rail.VAPOUR,
        score_eligible=True,
        quantity=Quantity.P_SAT,
        numeric=ResidualNumeric(
            MetricOperation.ABSOLUTE,
            "Pa",
            Decimal("1"),
            DecisionBand(Decimal("1"), "Pa", "synthetic"),
        ),
    )
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                public_source, "diagnosis-exposed", "synthetic fixture"
            ),
            reality_panel.RealityPanelSource(
                independent_source, "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    monkeypatch.setattr(
        score_module,
        "derive_store_stamp",
        lambda _root=None: {
            "kind": "battery_store_stamp",
            "residual_format": 2,
            "revision": "fixture",
            "rows_in": 0,
            "observations": 0,
            "works": 0,
            "experiments": 0,
            "queue": 0,
            "hard_issues": 0,
        },
    )

    summary_path = tmp_path / "summary.json"
    write_headline_summary_json(
        (residual,),
        summary_path,
        context=context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        root=tmp_path,
        catalog=observations,
    )
    headline = json.loads(summary_path.read_text(encoding="utf-8"))
    headline_count = sum(
        int(record.get("n_scored") or record.get("n") or 0)
        for record in headline.get("records", ())
        if isinstance(record, dict)
    )
    markdown_count = _headline_numeric_event_count(
        render_score_report(
            (residual,),
            context=context,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            root=tmp_path,
            catalog=observations,
        )
    )
    ledger_path = tmp_path / "residuals.jsonl"
    write_residuals_jsonl(
        (residual,), observations, ledger_path, root=tmp_path, catalog=observations
    )
    serialized_rows = tuple(
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line and not score_module.is_store_stamp_payload(json.loads(line))
    )
    assert headline_count == markdown_count == len(serialized_rows) == 0


def test_ambiguous_series_point_id_checks_each_registry_candidate(monkeypatch) -> None:
    from simulator.battery import reality_panel
    from simulator.battery.stable_ids import AmbiguousSeriesPointId, parse_series_point_id

    point_id = "synthetic-source::synthetic-record::T=1800:row=1:h=synthetic-hash"
    parsed = parse_series_point_id(point_id)
    assert isinstance(parsed, AmbiguousSeriesPointId)
    registered_candidate = "synthetic-source::synthetic-record"
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda *_args: frozenset({registered_candidate}),
    )
    resolver = _build_identity_resolver({}, identity_index={})
    row = {"reference": point_id}
    assert resolver.source_class(row) == "held-out"
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    empty_registry_resolver = _build_identity_resolver({}, identity_index={})
    assert empty_registry_resolver.source_class(row) == "unresolvable"
    assert partition_panel_rows((row,), resolver=empty_registry_resolver) == (
        (),
        (row,),
    )
    assert partition_panel_rows(
        (row,), resolver=empty_registry_resolver, catalog={}
    ) == ((), (row,))


def test_full_catalog_keeps_public_rows_and_resolves_ambiguous_points_in_cli(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import compilation_tier, migrate, reality_panel

    root = tmp_path / "repository"
    held_out_source = "synthetic-independent-source"
    public_source = "synthetic-public-source"
    non_panel_source = "synthetic-non-panel-source"
    held_out_record = f"{held_out_source}::synthetic-record"
    public_record = f"{public_source}::synthetic-record"
    non_panel_id = "synthetic-non-panel-observation"

    def observation(source: str, observation_id: str) -> SimpleNamespace:
        return SimpleNamespace(
            source_id=source,
            observation_id=observation_id,
            experiment_id=f"{source}::experiment::fixture",
            locator=None,
            provenance=None,
        )

    catalog = {
        held_out_record: observation(held_out_source, held_out_record),
        public_record: observation(public_source, public_record),
        non_panel_id: observation(non_panel_source, non_panel_id),
    }
    load_calls = []

    def load_observations(_root, tokens):
        load_calls.append(tokens)
        if tokens is None:
            return catalog
        assert tokens == (held_out_source,)
        return {
            observation_id: record
            for observation_id, record in catalog.items()
            if record.source_id == held_out_source
        }

    monkeypatch.setattr(leaderboard_module, "ROOT", root)
    monkeypatch.setattr(
        leaderboard_module,
        "load_config_bundle",
        lambda _root=None, **_kwargs: SimpleNamespace(feedstocks={}),
    )
    monkeypatch.setattr(migrate, "REPO_ROOT", root)
    monkeypatch.setattr(migrate, "load_aliases", lambda _path=None: {})
    monkeypatch.setattr(migrate, "_load_migrated_observations", load_observations)
    monkeypatch.setattr(
        compilation_tier, "_load_battery_compilation_comparisons", lambda _root: ()
    )
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                held_out_source, "independent", "synthetic fixture"
            ),
        ),
    )
    cached_resolver = leaderboard_module._cached_default_panel_identity_resolver
    cached_resolver.cache_clear()
    reality_panel._independent_identity_registry.cache_clear()
    reality_panel._load_reality_panel_observation_index.cache_clear()
    try:
        held_out_id = f"{held_out_record}::T=1900"
        public_id = f"{public_record}::T=1900"
        held_out_row = _row(held_out_source, held_out_id)
        public_row = _row(public_source, public_id)
        for row in (held_out_row, public_row):
            row.pop("source_id")
            candidate = row["candidate_observation"]
            assert isinstance(candidate, dict)
            candidate.pop("source_id")
        non_panel_row = _row(non_panel_source, non_panel_id)
        rows = (held_out_row, public_row, non_panel_row)

        result = leaderboard(rows, feedstock="all", level="row", limit=10)
        assert result["total"] == 2
        assert {row["observation_id"] for row in result["rows"]} == {
            public_id,
            non_panel_id,
        }

        plain_ledger = tmp_path / "synthetic-residuals.jsonl"
        plain_ledger.write_text(
            json.dumps({"kind": "battery_store_stamp", "residual_format": 2, "revision": "fixture"})
            + "\n"
            + "".join(json.dumps(row) + "\n" for row in rows),
            encoding="utf-8",
        )
        archive = tmp_path / "synthetic-residuals.tgz"
        _write_archive(archive, list(rows))
        for source_path in (plain_ledger, archive):
            output = tmp_path / f"{source_path.stem}-leaderboard.json"
            assert main(
                [
                    "--archive",
                    str(source_path),
                    "--feedstock",
                    "all",
                    "--format",
                    "json",
                    "--out",
                    str(output),
                ]
            ) == 0
            payload = json.loads(output.read_text(encoding="utf-8"))
            assert payload["total"] == 2
            assert {row["observation_id"] for row in payload["rows"]} == {
                public_id,
                non_panel_id,
            }
        assert load_calls == [None, (held_out_source,)]
    finally:
        cached_resolver.cache_clear()
        reality_panel._independent_identity_registry.cache_clear()
        reality_panel._load_reality_panel_observation_index.cache_clear()


def test_no_catalog_writer_resolves_legacy_wrapper_through_stable_ids(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import reality_panel
    from simulator.battery.stable_ids import (
        _identity_interpretations,
        _LEGACY_WRAPPED_REFERENCE_PATTERN,
    )

    reference = "synthetic-independent-observation"
    wrapper = "synthetic-prefix::synthetic-independent-observation::internal-analytical"
    assert wrapper not in {reference}
    assert _identity_interpretations(wrapper) == (reference,)
    wrapped_point = (
        "synthetic-prefix::synthetic-independent-source::"
        "synthetic-independent-record::T=1800::internal-analytical"
    )
    assert "synthetic-independent-source::synthetic-independent-record::T=1800" in (
        _identity_interpretations(wrapped_point)
    )
    independent_parent = "synthetic-source::synthetic-record"
    independent_point = f"{independent_parent}::T=1800"
    public_parent = "synthetic-public-source::synthetic-record"
    public_point = f"{public_parent}::T=1800"
    assert independent_parent in _identity_interpretations(independent_point)
    assert _LEGACY_WRAPPED_REFERENCE_PATTERN.fullmatch(independent_point) is None
    engine_point = (
        "engine:internal-analytical:"
        "synthetic-source::synthetic-record::T=1800"
    )
    engine_interpretations = _identity_interpretations(engine_point)
    assert independent_point in engine_interpretations
    assert independent_parent in engine_interpretations
    residual_key = (
        f"{independent_point}::p_sat::vapour::internal-analytical"
    )
    for key in (
        residual_key,
        f"{residual_key}::fo2_mode=shared_ladder",
    ):
        assert independent_parent in _identity_interpretations(key)
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda *_args: frozenset({reference, independent_parent}),
    )
    from simulator.battery import compilation_tier, migrate

    monkeypatch.setattr(migrate, "load_aliases", lambda _path=None: {})
    monkeypatch.setattr(
        compilation_tier,
        "_load_compilation_comparison_rows",
        lambda _path: pytest.fail("residual writer loaded a comparison sidecar"),
    )
    stamp = {
        "kind": "battery_store_stamp",
        "residual_format": 2,
        "revision": "fixture",
        "rows_in": 0,
        "observations": 0,
        "works": 0,
        "experiments": 0,
        "queue": 0,
        "hard_issues": 0,
    }
    monkeypatch.setattr(
        score_module,
        "derive_store_stamp",
        lambda _root=None: stamp,
    )
    residual = F.residual(
        key=wrapper,
        reference=wrapper,
        status=ResidualStatus.REFUSED,
    )
    path = tmp_path / "residuals.jsonl"
    write_residuals_jsonl((residual,), {}, path)
    data_rows = tuple(
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line and not score_module.is_store_stamp_payload(json.loads(line))
    )
    assert data_rows == ()

    independent_point_residual = F.residual(
        key=independent_point,
        reference=independent_point,
        status=ResidualStatus.REFUSED,
    )
    independent_path = tmp_path / "independent-point.jsonl"
    write_residuals_jsonl(
        (independent_point_residual,), {}, independent_path
    )
    independent_rows = tuple(
        json.loads(line)
        for line in independent_path.read_text(encoding="utf-8").splitlines()
        if line and not score_module.is_store_stamp_payload(json.loads(line))
    )
    assert independent_rows == ()

    public_observation = SimpleNamespace(
        source_id="synthetic-public-source",
        observation_id=public_point,
        experiment_id="synthetic-public-work::experiment::one",
        locator=None,
        provenance=None,
    )
    public_point_residual = replace(
        F.residual(
            key=public_point,
            reference=public_point,
            status=ResidualStatus.REFUSED,
        ),
        candidate_request=None,
    )
    public_path = tmp_path / "public-point.jsonl"
    write_residuals_jsonl(
        (public_point_residual,),
        {},
        public_path,
        root=tmp_path,
        catalog={public_point: public_observation},
    )
    public_rows = tuple(
        json.loads(line)
        for line in public_path.read_text(encoding="utf-8").splitlines()
        if line and not score_module.is_store_stamp_payload(json.loads(line))
    )
    assert len(public_rows) == 1


def test_legacy_temperature_qualified_key_resolves_qualified_catalog_identity() -> None:
    from simulator.battery.stable_ids import _identity_interpretations

    source_id = "synthetic-public-source"
    record_id = "synthetic-record"
    qualified_id = f"{source_id}::{record_id}"
    legacy_key = (
        f"{source_id}::{record_id}:T=1800::"
        f"{Engine.INTERNAL_ANALYTICAL.value}::delta_fG"
    )
    observation = SimpleNamespace(
        source_id=source_id,
        observation_id=qualified_id,
        experiment_id="synthetic-public-work::experiment::one",
        locator=None,
        provenance=None,
    )
    catalog = {qualified_id: observation}
    resolver = _build_identity_resolver(
        catalog,
        identity_index=_observation_source_index(catalog),
        registry_check=False,
    )
    row = {"reference": legacy_key}

    assert qualified_id in _identity_interpretations(legacy_key)
    assert resolver.source_class(row) == "public"
    assert resolver.source_ids(row) == (source_id,)


def test_fresh_score_entrypoint_classifies_reference_from_full_store_catalog(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import score_run
    from simulator.battery import reality_panel

    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )

    work = F.work("fixture-public-store")
    experiment = F.tabulation_experiment(work_id=work.work_id)
    reference = F.observation(
        "fixture-catalog-only-reference",
        experiment.experiment_id,
        F.o2_identity(),
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=work.work_id,
    )
    candidate = F.observation(
        "fixture-catalog-only-generated-candidate",
        experiment.experiment_id,
        F.o2_identity(),
        Decimal("1"),
        evidence=EvidenceClass.MODEL_DERIVED,
        source_id=work.work_id,
    )
    context = ScoreContext(
        {work.work_id: work},
        {experiment.experiment_id: experiment},
        {
            reference.observation_id: reference,
            candidate.observation_id: candidate,
        },
        root=tmp_path,
    )
    residual = F.residual(
        key=(
            f"{reference.observation_id}::delta_fG::thermochemistry::"
            "internal-analytical"
        ),
        reference=reference.observation_id,
        candidate=candidate.observation_id,
        status=ResidualStatus.MATCH,
        rail=Rail.THERMOCHEMISTRY,
        score_eligible=True,
        experiment_id=experiment.experiment_id,
    )
    unresolved_residual = F.residual(
        key="unresolvable-catalog-entrypoint-key",
        reference="unresolvable-catalog-entrypoint-reference",
        candidate=None,
        status=ResidualStatus.MATCH,
        rail=Rail.THERMOCHEMISTRY,
        score_eligible=True,
    )
    store_stamp = {
        "kind": "battery_store_stamp",
        "residual_format": 2,
        "revision": "catalog-entrypoint-fixture",
        "rows_in": 1,
        "observations": 2,
        "works": 1,
        "experiments": 1,
        "queue": 0,
        "hard_issues": 0,
    }
    monkeypatch.setattr(
        score_module, "derive_store_stamp", lambda _root=None: store_stamp
    )

    def emit_residual(score_context, *, _stream=None, engines=None, **_kwargs):
        _stream.append(residual, candidate)
        _stream.append(unresolved_residual, None)
        _stream.finalize(context=score_context, engines=engines)
        return (), {}, []

    monkeypatch.setattr(
        score_module,
        "_score_store_with_decisions",
        emit_residual,
    )
    monkeypatch.setattr(engine_cache, "_engine_cache_path_scope_state", lambda: None)
    monkeypatch.setattr(engine_cache, "engine_cache_counters", lambda reset=False: {})
    monkeypatch.setattr(
        engine_cache, "engine_cache_runtime_identities", lambda *, reset=False: {}
    )

    path = tmp_path / "catalog-entrypoint.jsonl"
    count, metadata = score_run._score_store_to_jsonl(
        context,
        path,
        root=tmp_path,
        catalog=context.observations,
        engines=(Engine.INTERNAL_ANALYTICAL,),
    )

    assert residual.candidate == candidate.observation_id
    assert count == 1
    rows = score_module.load_residuals_jsonl(
        path.with_name(path.name + ".partial")
    )
    assert len(rows) == 1
    assert rows[0]["reference"] == reference.observation_id
    assert all(
        row["reference"] != unresolved_residual.reference for row in rows
    )
    assert metadata.aggregate is not None
    assert metadata.aggregate.reality_panel["unresolved_counts"] == {
        "catalog_identity_not_found": 1
    }


def test_direct_writer_requires_catalog_for_unresolved_rows_but_always_hides_heldout(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import reality_panel

    source = "synthetic-independent-source"
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                source, "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda *_args: frozenset({source}),
    )
    work = F.work(source)
    experiment = F.tabulation_experiment(work_id=work.work_id)
    candidate = F.observation(
        "fixture-heldout-candidate",
        experiment.experiment_id,
        F.o2_identity(),
        Decimal("1"),
        evidence=EvidenceClass.MODEL_DERIVED,
        source_id=source,
    )
    heldout = F.residual(
        key="opaque-heldout-candidate-key",
        reference="opaque-heldout-candidate-reference",
        candidate=candidate.observation_id,
        status=ResidualStatus.MATCH,
        rail=Rail.THERMOCHEMISTRY,
        experiment_id=experiment.experiment_id,
    )
    unresolved = F.residual(
        key="opaque-unresolved-direct-writer-key",
        reference="opaque-unresolved-direct-writer-reference",
        candidate=None,
        status=ResidualStatus.MATCH,
        rail=Rail.THERMOCHEMISTRY,
    )
    stamp = {
        "kind": "battery_store_stamp",
        "residual_format": 2,
        "revision": "direct-writer-catalog-fixture",
        "rows_in": 1,
        "observations": 1,
        "works": 1,
        "experiments": 1,
        "queue": 0,
        "hard_issues": 0,
    }
    monkeypatch.setattr(score_module, "derive_store_stamp", lambda _root=None: stamp)

    heldout_path = tmp_path / "heldout-direct.jsonl"
    score_module.write_residuals_jsonl(
        (heldout,),
        {candidate.observation_id: candidate},
        heldout_path,
        root=tmp_path,
    )
    assert score_module.load_residuals_jsonl(heldout_path) == ()

    legacy_path = tmp_path / "legacy-direct.jsonl"
    score_module.write_residuals_jsonl(
        (unresolved,), {}, legacy_path, root=tmp_path
    )
    assert len(score_module.load_residuals_jsonl(legacy_path)) == 1

    catalog_path = tmp_path / "catalog-direct.jsonl"
    score_module.write_residuals_jsonl(
        (unresolved,), {}, catalog_path, root=tmp_path, catalog={}
    )
    assert score_module.load_residuals_jsonl(catalog_path) == ()


def test_temperature_qualified_pin_requires_an_exact_residual_reference(
    monkeypatch,
) -> None:
    from simulator.battery import reality_panel

    observation_id = "synthetic-public-temperature-observation"
    observation = SimpleNamespace(
        source_id="synthetic-public-temperature-source",
        observation_id=observation_id,
        experiment_id="synthetic-public-temperature-work::experiment::one",
        locator=None,
        provenance=None,
    )
    catalog = {observation_id: observation}
    identity_index = _observation_source_index(catalog)
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    residual = F.residual(
        key=(
            f"{observation.observation_id}::p_partial::vapour::"
            "internal-analytical"
        ),
        reference=observation.observation_id,
        status=ResidualStatus.MATCH,
        rail=Rail.VAPOUR,
        numeric=ResidualNumeric(
            MetricOperation.ABSOLUTE,
            "dimensionless",
            Decimal("0.1"),
            DecisionBand(Decimal("0.2"), "dimensionless", "fixture"),
        ),
    )
    pin = PinBandRecord(
        key=(
            f"{observation.observation_id}:T=1800::p_partial::vapour::"
            "internal-analytical"
        ),
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="exact-temperature coverage",
        centre=Decimal("0"),
        metric_operation=MetricOperation.ABSOLUTE.value,
        metric_unit="dimensionless",
        pin_band_value=Decimal("0.2"),
        pin_band_unit="dimensionless",
    )

    failures = pin_failures(
        (residual,),
        (pin,),
        observations=catalog,
        resolver=_build_identity_resolver(
            catalog, identity_index=identity_index
        ),
    )

    assert failures[0]["reason"] == "no_live_residual_for_reference"


def test_comparison_identity_classification_is_sticky_in_either_order(
    monkeypatch,
) -> None:
    from simulator.battery import reality_panel

    public_id = "synthetic-sticky-public-observation"
    held_out_id = "synthetic-sticky-independent-observation"
    catalog = {
        public_id: SimpleNamespace(
            source_id="synthetic-sticky-public-source",
            observation_id=public_id,
            experiment_id="synthetic-sticky-public-work::experiment::one",
            locator=None,
            provenance=None,
        ),
        held_out_id: SimpleNamespace(
            source_id=_REAL_PANEL_SOURCE,
            observation_id=held_out_id,
            experiment_id="synthetic-sticky-independent-work::experiment::one",
            locator=None,
            provenance=None,
        ),
    }
    identity_index = _observation_source_index(catalog)
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda *_args: frozenset({held_out_id, _REAL_PANEL_SOURCE}),
    )
    public_comparison = {
        "reference_id": public_id,
        "comparison_key": "shared-opaque-comparison-key",
    }
    held_out_comparison = {
        "reference_id": held_out_id,
        "comparison_key": "shared-opaque-comparison-key",
    }
    for ordered_comparisons in (
        (public_comparison, held_out_comparison),
        (held_out_comparison, public_comparison),
    ):
        resolver = _build_identity_resolver(
            catalog,
            comparison_rows=ordered_comparisons,
            identity_index=identity_index,
        )
        public_rows, held_out_rows = partition_panel_rows(
            ordered_comparisons, resolver=resolver, catalog=catalog
        )
        assert public_rows == ()
        assert held_out_rows == ordered_comparisons


def test_comparison_index_preserves_registry_held_out_class(monkeypatch) -> None:
    from simulator.battery import reality_panel

    public_source = "synthetic-public-source"
    public_id = "synthetic-public-observation"
    registry_alias = "synthetic-held-out-registry-alias"
    comparison_key = "synthetic-opaque-comparison-key"
    catalog = {
        public_id: SimpleNamespace(
            source_id=public_source,
            observation_id=public_id,
            experiment_id="synthetic-public-work::experiment::one",
            locator=None,
            provenance=None,
        )
    }
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                public_source, "diagnosis-exposed", "synthetic fixture"
            ),
            reality_panel.RealityPanelSource(
                "synthetic-independent-source", "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda *_args: frozenset({registry_alias}),
    )
    comparison = {
        "reference_id": public_id,
        "aliases": [registry_alias],
        "comparison_key": comparison_key,
        "comparison_channel": "nasa9_fit:internal-analytical",
    }
    resolver = reality_panel._build_identity_resolver(
        catalog,
        comparison_rows=(comparison,),
        identity_index=reality_panel._observation_source_index(catalog),
    )

    resolution = resolver.resolve({"key": comparison_key})
    assert resolution.source_class == "held-out"
    assert public_source in resolution.source_ids


def test_panel_identity_resolution_requires_observation_catalog() -> None:
    for operation in (
        lambda: partition_panel_rows(()),
        lambda: pin_failures((), ()),
    ):
        try:
            operation()
        except TypeError as exc:
            assert "requires observations" in str(exc)
        else:
            raise AssertionError("catalog-less panel identity resolution succeeded")


def test_vaporock_pins_do_not_resolve_as_species_locators() -> None:
    # NASA CEA uses bare species locators that collide with stripped pin keys.
    catalog, index = _load_reality_panel_observation_index(
        leaderboard_module.ROOT, sources=("nasa-cea-thermo",)
    )
    resolver = _build_identity_resolver(catalog, identity_index=index)
    pins = {
        record.old_key: record
        for record in load_pins()["pin_band_records"]
        if record.key.startswith("vapour_rail_validation_pins::")
    }
    vaporock = [
        pins[f"vapour_rail_validation_pins::{species}::vaporock"]
        for species in ("Al", "Ca", "Cr", "CrO2", "Fe", "K", "Mg", "Na", "SiO", "Ti")
    ]
    for pin in vaporock:
        assert resolver.resolve(pin).source_class == "unresolvable"
        assert _normalized_identity_values(pin.key) == (pin.key, pin.old_key)
        assert _normalized_identity_values(pin.old_key) == (pin.old_key,)
    panel = reality_panel_report_payloads(
        [pin_to_plain(pin) for pin in vaporock], resolver=resolver, engines=()
    )
    assert panel is not None
    assert panel["unresolved_counts"] == {"catalog_identity_not_found": 10}
    failures = pin_failures(
        [], vaporock, resolver=resolver, observations=catalog, catalog=catalog
    )
    assert failures == [
        {"reason": "no_live_residual_for_reference", "unattributed_unmatched_count": 10}
    ]


def test_vapour_pin_evidence_resolves_against_real_catalog() -> None:
    catalog, index = _load_reality_panel_observation_index(
        leaderboard_module.ROOT,
        sources=("kems-012-sossi-2019", "richter-et-al-2007", "kems-022-demaria-1971"),
    )
    resolver = _build_identity_resolver(catalog, identity_index=index)
    # Check additions against both held-out and pending-independent sources
    # in the panel manifest first. kems-022-demaria-1971 is still pending.
    assert {
        source
        for identities in resolver._vapour_aliases.values()
        for source in identities.values()
    } == {"kems-012-sossi-2019", "richter-et-al-2007"}
    migrated = {row["key"]: row for row in migrate_pin_records()["pin_band_records"]}
    pins = {
        record.old_key: record
        for record in load_pins()["pin_band_records"]
        if record.key.startswith("vapour_rail_validation_pins::")
    }
    for record in pins.values():
        assert migrated[record.key]["aliases"] == list(record.aliases)

    for species, source in (
        ("K", "kems-012-sossi-2019"),
        ("Mg", "richter-et-al-2007"),
        ("SiO", "richter-et-al-2007"),
    ):
        pin = pins[f"vapour_rail_validation_pins::{species}::mass_spec"]
        original = replace(pin, aliases=(pin.old_key,))
        assert resolver.resolve(original).source_class == "unresolvable"
        expected = resolver.resolve({"source_id": source})
        assert expected.source_class in {"public", "held-out"}
        assert expected.source_id == source
        assert resolver.resolve(pin) == expected

    na = pins["vapour_rail_validation_pins::Na::mass_spec"]
    assert resolver.resolve(na).source_class != "public"


def test_committed_public_pin_keys_have_explicit_unresolved_reasons(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from scripts import check_compilation_pin_sidecar as checker
    from simulator.battery import reality_panel

    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )

    loaded = load_pins()
    records = loaded["pin_band_records"]
    # These committed public pins have no live residual for the ten vaporock
    # keys; the four mass_spec keys have no pin-channel mapping. Keep each
    # expected reason literal so it does not come from the resolver under test.
    expected_reason_by_key = {
        "vapour_rail_validation_pins::Al::vaporock::p_sat::vapour::vaporock": "no_live_residual_for_reference",
        "vapour_rail_validation_pins::Ca::vaporock::p_sat::vapour::vaporock": "no_live_residual_for_reference",
        "vapour_rail_validation_pins::Cr::vaporock::p_sat::vapour::vaporock": "no_live_residual_for_reference",
        "vapour_rail_validation_pins::CrO2::vaporock::p_sat::vapour::vaporock": "no_live_residual_for_reference",
        "vapour_rail_validation_pins::Fe::vaporock::p_sat::vapour::vaporock": "no_live_residual_for_reference",
        "vapour_rail_validation_pins::K::mass_spec::p_sat::vapour::mass_spec": "unmapped_pin_channel",
        "vapour_rail_validation_pins::K::vaporock::p_sat::vapour::vaporock": "no_live_residual_for_reference",
        "vapour_rail_validation_pins::Mg::mass_spec::p_sat::vapour::mass_spec": "unmapped_pin_channel",
        "vapour_rail_validation_pins::Mg::vaporock::p_sat::vapour::vaporock": "no_live_residual_for_reference",
        "vapour_rail_validation_pins::Na::mass_spec::p_sat::vapour::mass_spec": "unmapped_pin_channel",
        "vapour_rail_validation_pins::Na::vaporock::p_sat::vapour::vaporock": "no_live_residual_for_reference",
        "vapour_rail_validation_pins::SiO::mass_spec::p_sat::vapour::mass_spec": "unmapped_pin_channel",
        "vapour_rail_validation_pins::SiO::vaporock::p_sat::vapour::vaporock": "no_live_residual_for_reference",
        "vapour_rail_validation_pins::Ti::vaporock::p_sat::vapour::vaporock": "no_live_residual_for_reference",
    }
    expected_unresolved = frozenset(expected_reason_by_key)
    expected_reason_counts = Counter(expected_reason_by_key.values())
    assert {record.key for record in records if record.key in expected_unresolved} == (
        expected_unresolved
    )
    assert all(
        reason
        == (
            "unmapped_pin_channel"
            if key.rsplit("::", 1)[-1] == "mass_spec"
            else "no_live_residual_for_reference"
        )
        for key, reason in expected_reason_by_key.items()
    )
    assert expected_reason_counts == Counter(
        {"no_live_residual_for_reference": 10, "unmapped_pin_channel": 4}
    )
    unresolved_records = tuple(
        record for record in records if record.key in expected_unresolved
    )
    assert {record.key for record in unresolved_records} == expected_unresolved

    # The pin reasons depend on these committed keys and their channels, not
    # on unrelated observations. An empty complete fixture keeps this audit
    # from deserializing the entire literature store while still exercising
    # fail-closed handling of unresolvable pin identities.
    monkeypatch.setattr(
        checker,
        "_load_reality_panel_observation_index",
        lambda _root, _sources=None: ({}, _observation_source_index({})),
    )

    residuals = tmp_path / "residuals.jsonl"
    residuals.write_text('{"kind":"battery_store_stamp","residual_format":2}\n', encoding="utf-8")
    sidecar = tmp_path / "compilation-comparisons.jsonl"
    sidecar.write_text("", encoding="utf-8")
    pins_path = tmp_path / "pins.yaml"
    pins_path.write_text(
        json.dumps(
            {"pin_band_records": [pin_to_plain(row) for row in unresolved_records]}
        ),
        encoding="utf-8",
    )

    resolvers = []
    build_resolver = checker._build_identity_resolver

    def capture_resolver(
        observations,
        *,
        comparison_rows=None,
        identity_index=None,
        registry_check=True,
    ):
        resolver = build_resolver(
            observations,
            comparison_rows=comparison_rows,
            identity_index=identity_index,
            registry_check=registry_check,
        )
        resolvers.append(resolver)
        return resolver

    monkeypatch.setattr(checker, "_build_identity_resolver", capture_resolver)
    assert checker.main(
        [
            "--residuals",
            str(residuals),
            "--sidecar",
            str(sidecar),
            "--pins",
            str(pins_path),
        ]
    ) == 1
    assert len(resolvers) == 1
    resolver = resolvers[0]
    observations = resolver.observations
    actual_reason_by_key = {}
    direct_failures = []
    for record in unresolved_records:
        single_failures = pin_failures(
            [],
            (record,),
            compilation_comparisons=(),
            observations=observations,
            catalog=observations,
            resolver=resolver,
        )
        assert len(single_failures) == 1
        actual_reason_by_key[record.key] = single_failures[0]["reason"]
        direct_failures.extend(single_failures)
    assert actual_reason_by_key == expected_reason_by_key

    direct_output = "\n".join(json.dumps(failure) for failure in direct_failures)
    assert '"centre"' not in direct_output
    assert '"pin_band"' not in direct_output
    for record in unresolved_records:
        for sentinel in (record.key, *record.aliases, record.old_key):
            if sentinel:
                assert sentinel not in direct_output
        if record.pin_band_value is not None:
            assert str(record.pin_band_value) not in direct_output

    checker_output = capsys.readouterr().out
    assert (
        f"pins_total={len(expected_unresolved)} matched=0 in_band=0 "
        f"outside_band=0 unmatched={len(expected_unresolved)}"
    ) in checker_output
    assert all(
        f'"{reason}": {count}' in checker_output
        for reason, count in expected_reason_counts.items()
    )
    assert not any(key in checker_output for key in expected_unresolved)
    assert '"centre"' not in checker_output
    assert '"pin_band"' not in checker_output
    assert not any(
        str(record.pin_band_value) in checker_output for record in unresolved_records
    )


def test_checker_counts_unbanded_public_pin_comparison_by_reason(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from scripts import check_compilation_pin_sidecar as checker
    from simulator.battery import reality_panel

    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )

    reference = "synthetic-public-observation"
    source = "synthetic-public-source"
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                source, "diagnosis-exposed", "synthetic fixture"
            ),
        ),
    )
    pin_key = (
        f"{reference}::delta_fG::thermochemistry::"
        f"{PinChannel.INTERNAL_ANALYTICAL.value}"
    )
    pin = PinBandRecord(
        key=pin_key,
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="unbanded public residual fixture",
        centre=Decimal("0.25"),
        pin_band_value=Decimal("0.05"),
    )
    residual = {
        "key": pin_key,
        "reference": reference,
        "status": ResidualStatus.MATCH.value,
        "numeric": {"value": "0.25"},
        "candidate_request": {
            "quantity": "delta_fG",
            "engine": Engine.INTERNAL_ANALYTICAL.value,
        },
    }
    observation = SimpleNamespace(
        source_id=source,
        observation_id=reference,
        experiment_id="synthetic-public-work::experiment::one",
        locator=None,
        provenance=None,
    )
    catalog = {reference: observation}
    residuals = tmp_path / "residuals.jsonl"
    residuals.write_text('{"kind":"battery_store_stamp","residual_format":2}\n' + json.dumps(residual) + "\n", encoding="utf-8")
    sidecar = tmp_path / "compilation-comparisons.jsonl"
    sidecar.write_text("", encoding="utf-8")
    pins_path = tmp_path / "pins.yaml"
    pins_path.write_text(
        json.dumps({"pin_band_records": [pin_to_plain(pin)]}),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        checker,
        "_load_reality_panel_observation_index",
        lambda _root, _sources=None: (catalog, _observation_source_index(catalog)),
    )

    assert checker.main(
        [
            "--residuals",
            str(residuals),
            "--sidecar",
            str(sidecar),
            "--pins",
            str(pins_path),
        ]
    ) == 1
    output = capsys.readouterr().out
    assert "pins_total=1" in output
    assert "unmatched=1 unbanded=1" in output
    assert '"unbanded_comparison": 1' in output

def test_pin_comparison_details_require_public_resolution_without_catalog(
    monkeypatch,
) -> None:
    from simulator.battery import reality_panel

    public_source = "synthetic-public-source"
    public_id = "synthetic-public-observation"
    observations = {
        public_id: SimpleNamespace(
            source_id=public_source,
            observation_id=public_id,
            experiment_id="synthetic-public-work::experiment::one",
            locator=None,
            provenance=None,
        )
    }
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                public_source, "diagnosis-exposed", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    pin_key = (
        "synthetic-opaque-reference::delta_fG::thermochemistry::nasa_cea_9"
    )
    pin = PinBandRecord(
        key=pin_key,
        aliases=(public_id,),
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="synthetic opaque comparison",
        centre=Decimal("0.25"),
        pin_band_value=Decimal("0.05"),
    )
    comparison = {
        "reference_id": "synthetic-opaque-comparison-reference",
        "quantity": "delta_fG",
        "comparison_channel": "nasa_cea_9",
        "comparison_key": pin_key,
        "status": "match",
        "value": "0.27",
        "band": "0.05",
    }
    details: list[dict[str, str]] = []

    pin_failures(
        (),
        (pin,),
        compilation_comparisons=(comparison,),
        observations=observations,
        comparisons=details,
    )

    assert details == []


def test_temperature_compilation_pin_alias_resolves_through_catalog_record(
    monkeypatch,
) -> None:
    from simulator.battery import reality_panel

    source_id = "synthetic-public-janaf-source"
    observation_id = "synthetic-public-janaf-observation"
    observations = {
        observation_id: SimpleNamespace(
            source_id=source_id,
            observation_id=observation_id,
            experiment_id="synthetic-public-janaf-work::experiment::one",
            locator=SimpleNamespace(record="record-1"),
            provenance=None,
        )
    }
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    alias = "synthetic::record-1:T=1100::nasa_cea_9::delta_fG_kJ_mol"
    pin = PinBandRecord(
        key=f"{alias}::delta_fG::thermochemistry::nasa_cea_9",
        aliases=(alias,),
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="synthetic public pin alias",
        centre=Decimal("0.25"),
        pin_band_value=Decimal("0.05"),
    )
    resolver = _build_identity_resolver(
        observations, identity_index=_observation_source_index(observations)
    )

    assert resolver.source_class(pin) == "public"


def test_held_out_temperature_pin_checks_residual_head_after_public_locator(
    monkeypatch,
) -> None:
    from simulator.battery import reality_panel
    from simulator.battery.pins import _pin_reference_identities
    from simulator.battery.score_report import _pin_failure_report_lines

    held_out_source = "synthetic-independent-source"
    held_out_head = f"{held_out_source}::synthetic-record:T=1900"
    public_source = "synthetic-public-source"
    public_id = "synthetic-public-observation"
    observations = {
        public_id: SimpleNamespace(
            source_id=public_source,
            observation_id=public_id,
            experiment_id="synthetic-public-work::experiment::one",
            locator=SimpleNamespace(record="synthetic-record"),
            provenance=None,
        )
    }
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                held_out_source, "independent", "synthetic fixture"
            ),
        ),
    )
    registry = frozenset({held_out_head})
    assert held_out_source not in registry
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: registry
    )
    pin = PinBandRecord(
        key=(
            f"{held_out_source}::synthetic-record:T=1900::"
            f"{Engine.INTERNAL_ANALYTICAL.value}::p_sat"
        ),
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="synthetic held-out residual head",
        centre=Decimal("0.25"),
        pin_band_value=Decimal("0.05"),
    )
    identities = _pin_reference_identities(pin)
    assert held_out_head in identities
    assert "synthetic-record" in identities
    resolver = _build_identity_resolver(
        observations, identity_index=_observation_source_index(observations)
    )

    assert resolver.source_class(pin) == "held-out"
    failures = pin_failures(
        (),
        (pin,),
        resolver=resolver,
        observations=observations,
        catalog=observations,
    )
    report = "\n".join(_pin_failure_report_lines(failures))
    assert "held_out_panel_pin" in report
    assert all(
        sentinel not in report
        for sentinel in (pin.key, "0.25", "0.05", "synthetic-record")
    )


@pytest.mark.parametrize(
    "independent_reference",
    (
        pytest.param(
            "synthetic-independent-source::synthetic-record::T=1800",
            id="series-point",
        ),
        pytest.param(
            "synthetic-independent-source::synthetic-record:T=1800",
            id="legacy-temperature",
        ),
    ),
)
@pytest.mark.parametrize(
    "key_form",
    (
        pytest.param("compilation", id="compilation-comparison-key"),
        pytest.param("residual", id="residual-key"),
    ),
)
def test_compilation_pin_uses_reference_field_for_held_out_classification(
    monkeypatch, independent_reference: str, key_form: str
) -> None:
    from simulator.battery import reality_panel
    from simulator.battery.pins import _pin_exact_reference_identities
    from simulator.battery.score_report import _pin_failure_report_lines

    compilation_key = (
        f"synthetic-compilation::{independent_reference}::nasa_cea_9::delta_fG_kJ_mol"
        if key_form == "compilation"
        else f"{independent_reference}::delta_fG::thermochemistry::nasa_cea_9"
    )
    pin = PinBandRecord(
        key=compilation_key,
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="synthetic comparison pin",
        centre=Decimal("0.25"),
        pin_band_value=Decimal("0.05"),
    )
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda _comparison_rows=None: frozenset({independent_reference}),
    )
    resolver = _build_identity_resolver(
        {}, identity_index=_observation_source_index({})
    )

    assert _pin_exact_reference_identities(pin) == (independent_reference,)
    assert resolver.source_class(pin) == "held-out"
    failures = pin_failures((), (pin,), resolver=resolver, observations={})
    report = "\n".join(_pin_failure_report_lines(failures))
    assert "held_out_panel_pin" in report
    assert all(
        sentinel not in report
        for sentinel in (
            compilation_key,
            independent_reference,
            "synthetic-record",
            "0.25",
            "0.05",
        )
    )


@pytest.mark.parametrize(
    "key_form",
    (
        pytest.param("compilation", id="compilation-comparison-key"),
        pytest.param("residual", id="residual-key"),
    ),
)
def test_compilation_pin_with_public_locator_checks_store_registry_interpretations(
    tmp_path: Path, monkeypatch, fresh_default_panel_identity_resolver, capsys,
    key_form: str,
) -> None:
    from simulator.battery import migrate, reality_panel
    from simulator.battery.score_report import _pin_failure_report_lines

    panel_sources = reality_panel.load_reality_panel()
    independent_source = next(
        source.source_id
        for source in panel_sources
        if source.exposure_class == "independent"
    )
    public_source = "synthetic-public-source"
    independent_reference = (
        f"{independent_source}::synthetic-record::T=1800"
    )
    public_reference = "synthetic-public-observation"
    compilation_key = (
        f"synthetic-compilation::{independent_reference}::nasa_cea_9::delta_fG_kJ_mol"
        if key_form == "compilation"
        else f"{independent_reference}::delta_fG::thermochemistry::nasa_cea_9"
    )
    root = tmp_path / "production-store"
    _write_complete_synthetic_panel_store(
        root,
        independent_reference,
        public_locator_record=compilation_key,
    )
    monkeypatch.setattr(migrate, "REPO_ROOT", root)
    observations = migrate.load_migrated_store(root)[2]
    comparison = {
        "reference_id": public_reference,
        "quantity": "delta_fG",
        "comparison_channel": "nasa_cea_9",
        "comparison_key": compilation_key,
        "status": ResidualStatus.MATCH.value,
        "value": "0.90",
        "band": "0.05",
    }
    resolver = _build_identity_resolver(
        observations,
        comparison_rows=(comparison,),
        identity_index=_observation_source_index(observations),
    )
    pin = PinBandRecord(
        key=compilation_key,
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="synthetic comparison pin",
        centre=Decimal("0.25"),
        pin_band_value=Decimal("0.05"),
    )

    assert resolver.exact_observation_sources[compilation_key] == (public_source,)
    assert independent_reference in resolver.independent_identities
    assert resolver.source_class(comparison) == "held-out"
    assert partition_panel_rows(
        (comparison,), resolver=resolver, catalog=observations
    ) == ((), (comparison,))
    assert resolver.source_class(pin) == "held-out"
    comparison_details: list[dict[str, str]] = []
    failures = pin_failures(
        (),
        (pin,),
        compilation_comparisons=(comparison,),
        observations=observations,
        catalog=observations,
        resolver=resolver,
        comparisons=comparison_details,
    )
    report = "\n".join(_pin_failure_report_lines(failures))

    assert comparison_details == []
    assert "held_out_panel_pin" in report
    assert all(
        sentinel not in report
        for sentinel in (
            compilation_key,
            independent_reference,
            "synthetic-record",
            "0.90",
            "0.25",
            "0.05",
        )
    )
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "key_form",
    (
        pytest.param("compilation", id="compilation-comparison-key"),
        pytest.param("residual", id="residual-key"),
    ),
)
def test_pin_secondary_interpretation_holds_out_public_primary_pin(
    monkeypatch, capsys, key_form: str
) -> None:
    from simulator.battery import reality_panel
    from simulator.battery.pins import (
        _pin_exact_reference_identities,
        _pin_reference_identities,
    )
    from simulator.battery.score_report import _pin_failure_report_lines

    primary_reference = (
        "synthetic-public-source::synthetic-independent-record::T=1800"
    )
    secondary_reference = "synthetic-independent-record"
    compilation_key = (
        f"synthetic-compilation::{primary_reference}::nasa_cea_9::delta_fG_kJ_mol"
        if key_form == "compilation"
        else f"{primary_reference}::delta_fG::thermochemistry::nasa_cea_9"
    )
    observations = {
        primary_reference: SimpleNamespace(
            source_id="synthetic-public-source",
            observation_id=primary_reference,
            experiment_id="synthetic-public-work::experiment::one",
            locator=None,
            provenance=None,
        )
    }
    pin = PinBandRecord(
        key=compilation_key,
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="synthetic identity-order pin",
        centre=Decimal("0.25"),
        pin_band_value=Decimal("0.05"),
    )
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda _comparison_rows=None: frozenset({secondary_reference}),
    )
    resolver = _build_identity_resolver(
        observations, identity_index=_observation_source_index(observations)
    )

    exact_references = _pin_exact_reference_identities(pin)
    assert exact_references == (primary_reference,)
    assert "synthetic-public-source" in resolver.exact_observation_sources[
        primary_reference
    ]
    assert secondary_reference in _pin_reference_identities(pin)
    assert resolver.source_class(pin) == "held-out"
    live_residual = {
        "key": f"{primary_reference}::delta_fG::thermochemistry::nasa_cea_9",
        "reference": primary_reference,
        "status": ResidualStatus.MATCH.value,
        "numeric": {"value": "0.90"},
        "candidate_request": {
            "quantity": "delta_fG",
            "engine": "nasa_cea_9",
        },
    }
    comparison = {
        "reference_id": primary_reference,
        "quantity": "delta_fG",
        "comparison_channel": "nasa_cea_9",
        "comparison_key": compilation_key,
        "status": ResidualStatus.MATCH.value,
        "value": "0.91",
        "band": "0.05",
    }
    comparison_details: list[dict[str, str]] = []
    failures = pin_failures(
        (live_residual,),
        (pin,),
        compilation_comparisons=(comparison,),
        resolver=resolver,
        observations=observations,
        catalog=observations,
        comparisons=comparison_details,
    )
    report = "\n".join(_pin_failure_report_lines(failures))
    assert "held_out_panel_pin" in report
    assert comparison_details == []
    assert all(
        sentinel not in report
        for sentinel in (
            compilation_key,
            primary_reference,
            secondary_reference,
            "1800",
            "0.90",
            "0.91",
            "0.25",
            "0.05",
        )
    )
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "key_form",
    (
        pytest.param("compilation", id="compilation-comparison-key"),
        pytest.param("residual", id="residual-key"),
    ),
)
def test_pin_secondary_interpretation_uses_store_registry_and_withholds_live_rows(
    tmp_path: Path, monkeypatch, fresh_default_panel_identity_resolver, capsys,
    key_form: str,
) -> None:
    from simulator.battery import migrate, reality_panel
    from simulator.battery.pins import _pin_exact_reference_identities
    from simulator.battery.score_report import _pin_failure_report_lines

    panel_sources = reality_panel.load_reality_panel()
    independent_source = next(
        source.source_id
        for source in panel_sources
        if source.exposure_class == "independent"
    )
    public_source = "synthetic-public-source"
    independent_reference = (
        f"{independent_source}::synthetic-independent-record::T=1800"
    )
    primary_reference = (
        f"{public_source}::synthetic-independent-record::T=1800"
    )
    compilation_key = (
        f"synthetic-compilation::{primary_reference}::nasa_cea_9::delta_fG_kJ_mol"
        if key_form == "compilation"
        else f"{primary_reference}::delta_fG::thermochemistry::nasa_cea_9"
    )
    root = tmp_path / "production-store"
    _write_complete_synthetic_panel_store(
        root,
        independent_reference,
        public_observation_id=primary_reference,
    )
    monkeypatch.setattr(migrate, "REPO_ROOT", root)
    observations = migrate.load_migrated_store(root)[2]
    comparison = {
        "reference_id": primary_reference,
        "quantity": "delta_fG",
        "comparison_channel": "nasa_cea_9",
        "comparison_key": compilation_key,
        "status": ResidualStatus.MATCH.value,
        "value": "0.91",
        "band": "0.05",
    }
    resolver = _build_identity_resolver(
        observations,
        comparison_rows=(comparison,),
        identity_index=_observation_source_index(observations),
    )
    pin = PinBandRecord(
        key=compilation_key,
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="synthetic identity-order pin",
        centre=Decimal("0.25"),
        pin_band_value=Decimal("0.05"),
    )
    live_residual = {
        "key": f"{primary_reference}::delta_fG::thermochemistry::nasa_cea_9",
        "reference": primary_reference,
        "status": ResidualStatus.MATCH.value,
        "numeric": {"value": "0.90"},
        "candidate_request": {
            "quantity": "delta_fG",
            "engine": "nasa_cea_9",
        },
    }

    assert _pin_exact_reference_identities(pin) == (primary_reference,)
    assert resolver.exact_observation_sources[primary_reference] == (public_source,)
    assert resolver.source_class(pin) == "held-out"
    assert resolver.source_class(live_residual) == "held-out"
    assert resolver.source_class(comparison) == "held-out"
    comparison_details: list[dict[str, str]] = []
    failures = pin_failures(
        (live_residual,),
        (pin,),
        compilation_comparisons=(comparison,),
        observations=observations,
        catalog=observations,
        resolver=resolver,
        comparisons=comparison_details,
    )
    report = "\n".join(_pin_failure_report_lines(failures))

    assert comparison_details == []
    assert "held_out_panel_pin" in report
    assert all(
        sentinel not in report
        for sentinel in (
            compilation_key,
            primary_reference,
            independent_reference,
            "synthetic-independent-record",
            "1800",
            "0.90",
            "0.91",
            "0.25",
            "0.05",
        )
    )
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "key_form",
    (
        pytest.param("plain-residual", id="plain-residual"),
        pytest.param("legacy-temperature-residual", id="legacy-temperature"),
        pytest.param("series-point-residual", id="r29-series-point-residual"),
        pytest.param("compilation-legacy-reference", id="compilation-legacy"),
        pytest.param(
            "compilation-series-point-reference",
            id="r29-compilation-series-point-reference",
        ),
    ),
)
@pytest.mark.parametrize(
    "held_out_interpretation",
    (
        pytest.param("complete-value", id="complete-value"),
        pytest.param(
            "temperature-qualified-reference",
            id="temperature-qualified-reference",
        ),
        pytest.param("primary-normalized", id="primary-normalized"),
        pytest.param("secondary-normalized", id="secondary-normalized"),
        pytest.param("none", id="none"),
    ),
)
@pytest.mark.parametrize(
    "held_out_method",
    (
        pytest.param("registry-hit", id="registry-hit"),
        pytest.param("held-out-comparison", id="held-out-comparison"),
        pytest.param("independent-catalog-source", id="independent-catalog-source"),
    ),
)
@pytest.mark.parametrize(
    "public_sibling_kind",
    (
        pytest.param("none", id="no-sibling"),
        pytest.param("normalized", id="r29-public-normalized-sibling"),
        pytest.param("complete-value", id="r28-exact-public-complete-key"),
    ),
)
def test_held_out_precedes_public_identity_resolution_across_key_forms(
    tmp_path: Path,
    monkeypatch,
    fresh_default_panel_identity_resolver,
    key_form: str,
    held_out_interpretation: str,
    held_out_method: str,
    public_sibling_kind: str,
) -> None:
    from simulator.battery import migrate, reality_panel
    from simulator.battery.score_report import _pin_failure_report_lines

    source_prefix = "synthetic-record-source"
    record = "synthetic-record"
    plain_reference = f"{source_prefix}::{record}"
    series_reference = f"{source_prefix}::{record}::T=1800:row=1:h=synthetic"
    legacy_reference = f"{source_prefix}::{record}:T=1800"
    if key_form == "plain-residual":
        key = f"{plain_reference}::delta_fG::thermochemistry::nasa_cea_9"
    elif key_form == "legacy-temperature-residual":
        key = f"{legacy_reference}::delta_fG::thermochemistry::nasa_cea_9"
    elif key_form == "series-point-residual":
        key = f"{series_reference}::delta_fG::thermochemistry::nasa_cea_9"
    elif key_form == "compilation-legacy-reference":
        key = f"synthetic-compilation::{legacy_reference}::nasa_cea_9::delta_fG_kJ_mol"
    else:
        key = f"synthetic-compilation::{series_reference}::nasa_cea_9::delta_fG_kJ_mol"

    primary = f"{source_prefix}::{record}"
    # This literal table records the grammar contract independently of the
    # parser under test; it controls target availability and explicit skips.
    interpretation_targets = {
        "plain-residual": {
            "complete-value": key,
            "temperature-qualified-reference": None,
            "primary-normalized": primary,
            "secondary-normalized": None,
        },
        "legacy-temperature-residual": {
            "complete-value": key,
            "temperature-qualified-reference": legacy_reference,
            "primary-normalized": primary,
            "secondary-normalized": None,
        },
        "series-point-residual": {
            "complete-value": key,
            "temperature-qualified-reference": series_reference,
            "primary-normalized": primary,
            "secondary-normalized": record,
        },
        "compilation-legacy-reference": {
            "complete-value": key,
            "temperature-qualified-reference": legacy_reference,
            "primary-normalized": primary,
            "secondary-normalized": None,
        },
        "compilation-series-point-reference": {
            "complete-value": key,
            "temperature-qualified-reference": series_reference,
            "primary-normalized": primary,
            "secondary-normalized": record,
        },
    }
    targets_for_form = interpretation_targets[key_form]
    temperature_qualified_reference = targets_for_form[
        "temperature-qualified-reference"
    ]
    secondary_normalized = targets_for_form["secondary-normalized"]
    expected_identities = {
        identity for identity in targets_for_form.values() if identity is not None
    }
    normalized_identities = reality_panel._normalized_identity_values(key)
    assert set(normalized_identities) == expected_identities

    if held_out_interpretation == "none":
        target = ""
    else:
        target = targets_for_form[held_out_interpretation]
        if target is None:
            pytest.skip(
                "literal grammar table has no "
                f"{held_out_interpretation} interpretation for {key_form}"
            )
        assert target in normalized_identities

    if public_sibling_kind == "normalized":
        normalized_sibling = next(
            (
                identity
                for identity in (
                    primary,
                    secondary_normalized,
                    temperature_qualified_reference,
                )
                if identity is not None
                and identity != target
                and identity != key
                and identity in expected_identities
            ),
            None,
        )
        if normalized_sibling is None:
            pytest.skip(
                "literal grammar table has no distinct normalized public sibling"
            )
    elif public_sibling_kind == "complete-value" and target == key:
        pytest.skip("complete value cannot be a sibling of itself")

    panel_sources = reality_panel.load_reality_panel()
    independent_source = next(
        source.source_id
        for source in panel_sources
        if source.exposure_class == "independent"
    )
    if held_out_interpretation == "none":
        store_independent_id = "synthetic-registry-anchor"
    elif held_out_method == "registry-hit":
        store_independent_id = target
    else:
        store_independent_id = "synthetic-registry-anchor"
    root = tmp_path / "production-store"
    _write_complete_synthetic_panel_store(root, store_independent_id)
    monkeypatch.setattr(migrate, "REPO_ROOT", root)
    observations = dict(migrate.load_migrated_store(root)[2])

    comparison_rows: tuple[dict[str, str], ...] = ()
    if held_out_interpretation != "none" and held_out_method == "held-out-comparison":
        comparison_reference = (
            "synthetic-comparison-source::synthetic-comparison-record::T=1700"
        )
        observations[comparison_reference] = F.observation(
            comparison_reference,
            "synthetic-comparison-work::experiment::one",
            F.psat_identity("Na"),
            Decimal("1"),
            source_id=independent_source,
        )
        comparison_rows = (
            {
                "comparison_key": target,
                "reference_id": comparison_reference,
                "quantity": "delta_fG",
                "comparison_channel": "nasa_cea_9",
                "status": ResidualStatus.MATCH.value,
                "value": "0.90",
                "band": "0.05",
            },
        )
    elif (
        held_out_interpretation != "none"
        and held_out_method == "independent-catalog-source"
    ):
        if held_out_interpretation == "complete-value":
            independent_observation_id = target
        elif held_out_interpretation == "temperature-qualified-reference":
            independent_observation_id = target
        elif held_out_interpretation == "primary-normalized":
            independent_observation_id = f"{target}::T=1700"
        else:
            independent_observation_id = (
                f"synthetic-independent-point::{target}::T=1700"
            )
        observations[independent_observation_id] = F.observation(
            independent_observation_id,
            "synthetic-independent-work::experiment::one",
            F.psat_identity("Na"),
            Decimal("1"),
            source_id=independent_source,
        )

    public_sibling = (
        key
        if public_sibling_kind == "complete-value"
        else normalized_sibling
        if public_sibling_kind == "normalized"
        else None
    )
    if public_sibling is not None:
        observations[public_sibling] = F.observation(
            public_sibling,
            "synthetic-public-work::experiment::one",
            F.psat_identity("Na"),
            Decimal("1"),
            source_id="synthetic-public-source",
        )

    resolver = _build_identity_resolver(
        observations,
        comparison_rows=comparison_rows,
        identity_index=_observation_source_index(observations),
    )
    pin = PinBandRecord(
        key=key,
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="synthetic cross-product pin",
        centre=Decimal("0.25"),
        pin_band_value=Decimal("0.05"),
    )
    should_be_held_out = held_out_interpretation != "none"
    assert (resolver.source_class(pin) == "held-out") is should_be_held_out
    if held_out_method == "registry-hit" and should_be_held_out:
        assert target in resolver.independent_identities
    elif held_out_method == "held-out-comparison" and should_be_held_out:
        assert target not in resolver.independent_identities
        assert resolver.comparison_sources[target].source_class == "held-out"
    elif held_out_method == "independent-catalog-source" and should_be_held_out:
        assert target not in resolver.independent_identities
        target_sources = (
            *resolver.exact_observation_sources.get(target, ()),
            *resolver.observation_sources.get(target, ()),
        )
        assert any(
            resolver.exposures.get(source_id) == "independent"
            for source_id in target_sources
        )
    elif not should_be_held_out:
        assert not any(
            identity in resolver.independent_identities
            or any(
                resolver.exposures.get(source_id) == "independent"
                for source_id in resolver.observation_sources.get(identity, ())
            )
            for identity in normalized_identities
        )
    if public_sibling is not None:
        assert resolver.exact_observation_sources[public_sibling] == (
            "synthetic-public-source",
        )

    if should_be_held_out:
        failures = pin_failures(
            (),
            (pin,),
            compilation_comparisons=comparison_rows,
            observations=observations,
            catalog=observations,
            resolver=resolver,
        )
        report = "\n".join(_pin_failure_report_lines(failures))
        assert "held_out_panel_pin" in report
        assert all(
            sentinel not in report
            for sentinel in (key, "0.90", "0.25", "0.05")
        )


def test_residual_pin_interpretation_never_uses_quantity_as_reference() -> None:
    from simulator.battery.pins import _pin_exact_reference_identities

    pin = PinBandRecord(
        key=(
            "synthetic-public-residual-reference::p_sat::vapour::"
            "internal-analytical"
        ),
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="synthetic residual pin",
    )

    references = _pin_exact_reference_identities(pin)

    assert references == ("synthetic-public-residual-reference",)
    assert "p_sat" not in references

    temperature_pin = PinBandRecord(
        key=(
            "synthetic-public-source::synthetic-record:T=1800::"
            "internal-analytical::p_sat"
        ),
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="synthetic temperature-qualified residual pin",
    )
    temperature_references = _pin_exact_reference_identities(temperature_pin)
    assert temperature_references == (
        "synthetic-public-source::synthetic-record:T=1800",
    )
    assert "p_sat" not in temperature_references


def test_pin_failure_details_require_public_pin_and_live_row(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from simulator.battery import reality_panel
    from simulator.battery.score_report import _pin_failure_report_lines

    public_source = "synthetic-public-source"
    pin = PinBandRecord(
        key=(
            "synthetic-opaque-legacy-reference::delta_fG::"
            "thermochemistry::nasa_cea_9"
        ),
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="synthetic opaque legacy pin",
        centre=Decimal("0.25"),
        pin_band_value=Decimal("0.05"),
    )
    comparison = {
        "reference_id": "synthetic-public-alias",
        "quantity": "delta_fG",
        "comparison_channel": "nasa_cea_9",
        "comparison_key": pin.key,
        "status": "match",
        "value": "0.90",
        "band": "0.05",
    }

    class Resolver:
        exposures = {}
        comparison_sources = {}
        observations = {}

        def resolve(self, row):
            if isinstance(row, PinBandRecord) or (
                isinstance(row, dict)
                and row.get("key") == pin.key
            ):
                return reality_panel._IdentityResolution("unresolvable", (), "")
            return reality_panel._IdentityResolution(
                "public", (public_source,), public_source
            )

        def source_class(self, row):
            return self.resolve(row).source_class

    comparisons: list[dict[str, str]] = []
    failures = pin_failures(
        (),
        (pin,),
        compilation_comparisons=(comparison,),
        resolver=Resolver(),
        comparisons=comparisons,
    )

    assert {
        row["reason"]: row.get("unattributed_unmatched_count") for row in failures
    } == {"outside_pin_band": 1, "unresolved_pin_comparison": 1}
    assert comparisons == []
    assert all(
        not {"key", "reference", "centre", "pin_band", "live"}.intersection(row)
        for row in failures
    )
    report_lines = _pin_failure_report_lines(failures)
    assert any(
        "unresolved_pin_comparison: 1 unattributed" in line
        for line in report_lines
    )
    assert all(
        sentinel not in "\n".join(report_lines)
        for sentinel in (pin.key, "0.25", "0.05", "0.90")
    )

    from scripts import check_compilation_pin_sidecar as checker

    residuals_path = tmp_path / "residuals.jsonl"
    sidecar_path = tmp_path / "compilation-comparisons.jsonl"
    pins_path = tmp_path / "pins.yaml"
    residuals_path.write_text('{"kind":"battery_store_stamp","residual_format":2}\n', encoding="utf-8")
    sidecar_path.write_text("", encoding="utf-8")
    pins_path.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(
        checker,
        "load_pins",
        lambda _path=None: {"pin_band_records": (pin,), "key_map": {}},
    )
    monkeypatch.setattr(
        checker, "_load_compilation_comparison_rows", lambda _path: (comparison,)
    )
    monkeypatch.setattr(
        checker,
        "_load_reality_panel_observation_index",
        lambda _root, _sources=None: ({}, {}),
    )
    monkeypatch.setattr(
        checker, "_build_identity_resolver", lambda *args, **kwargs: Resolver()
    )
    monkeypatch.setattr(checker, "load_residuals_jsonl", lambda _path: ())
    assert checker.main(
        [
            "--residuals",
            str(residuals_path),
            "--sidecar",
            str(sidecar_path),
            "--pins",
            str(pins_path),
        ]
    ) == 1
    checker_output = capsys.readouterr().out
    assert "unmatched=1" in checker_output
    assert '"unresolved_pin_comparison": 1' in checker_output
    assert all(
        sentinel not in checker_output
        for sentinel in (pin.key, "0.25", "0.05", "0.90")
    )


def test_pin_failure_paths_withhold_details_when_live_alias_is_unresolved() -> None:
    from simulator.battery import reality_panel
    from simulator.battery.score_report import _pin_failure_report_lines

    public_reference = "synthetic-public-reference"
    unknown_alias = "synthetic-unknown-live-alias"
    residual_pin = PinBandRecord(
        key=f"{public_reference}::delta_fG::vapour::internal-analytical",
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="synthetic live-row privacy case",
        centre=Decimal("0.25"),
        pin_band_value=Decimal("0.05"),
    )
    residual = {
        "key": residual_pin.key,
        "reference": public_reference,
        "status": "match",
        "numeric": {"value": "0.90"},
        "unknown_alias": unknown_alias,
    }
    comparison_pin = PinBandRecord(
        key=f"{public_reference}::delta_fG::thermochemistry::nasa_cea_9",
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="synthetic comparison privacy case",
        centre=Decimal("0.25"),
        pin_band_value=Decimal("0.05"),
    )
    comparison = {
        "reference_id": public_reference,
        "quantity": "delta_fG",
        "comparison_channel": "nasa_cea_9",
        "comparison_key": comparison_pin.key,
        "status": "match",
        "value": "0.90",
        "band": "0.05",
        "unknown_alias": unknown_alias,
    }

    class Resolver:
        exposures = {}
        comparison_sources = {}
        observations = {}

        def resolve(self, row):
            if isinstance(row, dict) and row.get("unknown_alias") == unknown_alias:
                return reality_panel._IdentityResolution("unresolvable", (), "")
            return reality_panel._IdentityResolution(
                "public", ("synthetic-public-source",), "synthetic-public-source"
            )

        def source_class(self, row):
            return self.resolve(row).source_class

    residual_failures = pin_failures(
        (residual,), (residual_pin,), resolver=Resolver()
    )
    comparison_details: list[dict[str, str]] = []
    comparison_failures = pin_failures(
        (),
        (comparison_pin,),
        compilation_comparisons=(comparison,),
        resolver=Resolver(),
        comparisons=comparison_details,
    )

    assert {
        row["reason"]: row.get("unattributed_unmatched_count")
        for row in residual_failures
    } == {"outside_pin_band": 1}
    assert {
        row["reason"]: row.get("unattributed_unmatched_count")
        for row in comparison_failures
    } == {"outside_pin_band": 1, "unresolved_pin_comparison": 1}
    assert comparison_details == []
    for failures in (residual_failures, comparison_failures):
        report = "\n".join(_pin_failure_report_lines(failures))
        assert all(
            sentinel not in report
            for sentinel in (
                residual_pin.key,
                comparison_pin.key,
                public_reference,
                unknown_alias,
                "0.25",
                "0.05",
                "0.90",
            )
        )


def test_no_catalog_unresolvable_pin_failure_is_counted_without_details(
    monkeypatch,
) -> None:
    from simulator.battery import reality_panel

    public_source = "synthetic-public-source"
    public_id = "synthetic-public-observation"
    opaque_reference = "synthetic-unresolvable-reference"
    observations = {
        public_id: SimpleNamespace(
            source_id=public_source,
            observation_id=public_id,
            experiment_id="synthetic-public-work::experiment::one",
            locator=None,
            provenance=None,
        )
    }
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                public_source, "diagnosis-exposed", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    key = (
        f"{opaque_reference}::delta_fG::thermochemistry::"
        f"{PinChannel.INTERNAL_ANALYTICAL.value}"
    )
    pin = PinBandRecord(
        key=key,
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="synthetic outside-band fixture",
        centre=Decimal("0.25"),
        pin_band_value=Decimal("0.05"),
    )
    residual = F.residual(
        key=key,
        reference=opaque_reference,
        status=ResidualStatus.MATCH,
        rail=Rail.THERMOCHEMISTRY,
        numeric=ResidualNumeric(
            MetricOperation.ABSOLUTE,
            "kJ_per_declared_mol_basis",
            Decimal("0.90"),
            DecisionBand(Decimal("0.05"), "kJ_per_declared_mol_basis", "fixture"),
        ),
    )
    resolver = reality_panel._build_identity_resolver(
        observations, identity_index={public_id: (public_source,)}
    )

    failures = pin_failures(
        (residual,),
        (pin,),
        observations=observations,
        catalog=None,
        resolver=resolver,
    )

    assert failures == [
        {"reason": "outside_pin_band", "unattributed_unmatched_count": 1}
    ]
    assert not {"key", "centre", "live", "delta"}.intersection(failures[0])


def test_row_json_mismatch_without_heldout_rows_emits_no_panel(
    tmp_path: Path,
) -> None:
    public_source = "synthetic-public-source"
    public_id = "synthetic-public-observation"
    public = _row(public_source, public_id)
    held_out = _row(
        "synthetic-independent-source",
        "synthetic-independent-observation",
    )
    observations = {
        public_id: SimpleNamespace(
            source_id=public_source,
            observation_id=public_id,
            experiment_id="synthetic-public-work::experiment::one",
            locator=None,
            provenance=None,
        )
    }
    ledger = tmp_path / "residuals.jsonl"
    ledger.write_text(
        '{"kind":"battery_store_stamp","residual_format":2}\n'
        + "".join(json.dumps(row, sort_keys=True) + "\n" for row in (public, held_out)),
        encoding="utf-8",
    )
    sidecar = tmp_path / "reality-panels.json"
    write_reality_panel_report(
        sidecar,
        {"panel_id": "reality-panel-v1", "classes": {}, "headline_rows": []},
    )

    assert decide_reality_panel(
        (public,), observations=observations, sidecar_path=sidecar
    ) is None


def test_payload_markdown_and_summary_use_the_verified_panel_sidecar(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import reality_panel

    source = "synthetic-independent-source"
    rows = [
        _row(source, f"{source}::payload-writer-{index}", value=f"0.{index}")
        for index in range(1, 4)
    ]
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                source, "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda *_args: frozenset(
            {source, *(row["reference"] for row in rows)}
        ),
    )
    battery = tmp_path / "data" / "battery"
    battery.mkdir(parents=True)
    ledger = battery / "residuals.jsonl"
    ledger.write_text(
        '{"kind":"battery_store_stamp","residual_format":2}\n'
        + "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )
    panel = reality_panel_report_payloads(
        rows, observations={}, engines=(Engine.INTERNAL_ANALYTICAL,)
    )
    assert panel is not None
    write_reality_panel_report(battery / "reality-panels.json", panel)
    markdown = render_score_report_from_payloads(
        rows,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        hostname="payload-writer-test",
        observations={},
        output_directory=battery,
    )
    summary_path = battery / "score-summary.json"
    score_module.write_headline_summary_from_payloads_json(
        rows,
        summary_path,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        observations={},
    )

    assert _reality_panel_section(markdown)
    assert (
        json.loads(summary_path.read_text(encoding="utf-8"))["reality_panels"]
        == panel
    )


def test_leaderboard_source_uses_candidate_attribution_not_panel_identity() -> None:
    candidate_id = "synthetic-candidate-source::synthetic-candidate-observation"
    reference_id = "synthetic-reference-source::synthetic-stored-observation"
    row = _row("synthetic-candidate-source", reference_id)
    row.pop("source_id")
    row.pop("reference")
    row["observation_id"] = reference_id
    candidate = row["candidate_observation"]
    candidate.pop("source_id")
    candidate["observation_id"] = candidate_id
    observations = {
        reference_id: SimpleNamespace(
            source_id="synthetic-reference-source",
            observation_id=reference_id,
            experiment_id="synthetic-reference-experiment",
            locator=None,
            provenance=None,
        ),
        candidate_id: SimpleNamespace(
            source_id="synthetic-candidate-source",
            observation_id=candidate_id,
            experiment_id="synthetic-candidate-experiment",
            locator=None,
            provenance=None,
        ),
    }
    result = leaderboard(
        [row],
        feedstock="all",
        level="row",
        limit=10,
        catalog=observations,
    )
    assert result["rows"][0]["source"] == "synthetic-candidate-source"
    assert "synthetic-reference-source" not in json.dumps(result)
    assert "reality_panels" not in result



def test_leaderboard_source_prefers_explicit_candidate_attribution() -> None:
    candidate_source = "synthetic-candidate-source"
    reference_source = "synthetic-reference-source"
    row = _row(reference_source, "synthetic-reference-observation")
    row["candidate_observation"]["source_id"] = candidate_source
    candidate_id = "synthetic-candidate-observation"
    row["candidate_observation"]["observation_id"] = candidate_id
    reference_id = row["reference"]
    catalog = {
        candidate_id: SimpleNamespace(
            source_id=candidate_source,
            observation_id=candidate_id,
            experiment_id="synthetic-candidate-work::experiment::one",
            locator=None,
            provenance=None,
        ),
        reference_id: SimpleNamespace(
            source_id=reference_source,
            observation_id=reference_id,
            experiment_id="synthetic-reference-work::experiment::one",
            locator=None,
            provenance=None,
        ),
    }

    result = leaderboard(
        [row], feedstock="all", level="row", limit=10, catalog=catalog
    )

    assert result["rows"][0]["source"] == candidate_source

def test_manifest_source_label_alone_is_not_catalog_identity(monkeypatch) -> None:
    from simulator.battery import reality_panel

    diagnosis_source = "diagnosis-exposed-manifest-source"
    independent_source = "synthetic-independent-source"
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda *_args: frozenset({independent_source}),
    )
    resolver = _build_identity_resolver(
        {}, identity_index={}
    )
    resolver.exposures[diagnosis_source] = "diagnosis-exposed"

    diagnosis_label = {"source_id": diagnosis_source}
    assert resolver.source_ids(diagnosis_label) == ()
    assert resolver.source_class(diagnosis_label) == "unresolvable"
    assert resolver.source_id(diagnosis_label) == ""
    candidate_diagnosis_label = {
        "candidate_observation": {"source_id": diagnosis_source}
    }
    assert resolver.source_class(candidate_diagnosis_label) == "unresolvable"
    assert resolver.source_class({"source_id": independent_source}) == "held-out"


def test_unresolved_carried_identity_restricts_a_public_sibling(monkeypatch) -> None:
    from simulator.battery import reality_panel

    public_id = "synthetic-unresolved-sibling-public"
    held_out_id = "synthetic-unresolved-sibling-independent"
    observations = {
        public_id: SimpleNamespace(
            source_id="synthetic-unresolved-sibling-public-source",
            observation_id=public_id,
            experiment_id="synthetic-unresolved-sibling-public-work::experiment::one",
            locator=None,
            provenance=None,
        ),
        held_out_id: SimpleNamespace(
            source_id=_REAL_PANEL_SOURCE,
            observation_id=held_out_id,
            experiment_id="synthetic-unresolved-sibling-independent-work::experiment::one",
            locator=None,
            provenance=None,
        ),
    }
    identity_index = _observation_source_index(observations)
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )
    resolver = _build_identity_resolver(
        observations, identity_index=identity_index
    )
    row = _row(observations[public_id].source_id, public_id)
    row["aliases"] = ["unresolved-carried-alias"]
    assert resolver.source_class(row) == "unresolvable"
    assert partition_panel_rows(
        (row,), resolver=resolver, catalog=observations
    ) == ((), (row,))

    row["aliases"] = ["unresolved-carried-alias", held_out_id]
    assert resolver.source_class(row) == "held-out"


def test_scorer_cli_omits_panel_when_any_row_filter_is_active(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import reality_panel

    source = "synthetic-independent-source"
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                source, "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda *_args: frozenset({source}),
    )
    rows = []
    for index in range(1, 5):
        row = _row(source, f"{source}::scorer-filter-{index}", value=f"0.{index}")
        row["work_id"] = "work-1" if index <= 3 else "work-2"
        row["rail"] = "vapour" if index <= 3 else "thermochemistry"
        row["candidate_observation"]["identity"]["species"]["formula"] = (
            "SiO" if index <= 3 else "FeO"
        )
        rows.append(row)

    stamp = {
        "kind": "battery_store_stamp",
        "residual_format": 2,
        "revision": "fixture",
        "rows_in": 4,
        "observations": 4,
        "works": 2,
        "experiments": 4,
        "queue": 0,
        "hard_issues": 0,
    }
    engines = (Engine.INTERNAL_ANALYTICAL,)
    monkeypatch.setattr(score_module, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(scorer_cli, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(scorer_cli, "load_residuals_stamp", lambda _path: stamp)
    monkeypatch.setattr(scorer_cli, "emit_store_stamp_mismatch_warning", lambda *_: None)
    monkeypatch.setattr(scorer_cli, "load_legacy_score_rows", lambda _root=None: ())
    monkeypatch.setattr(scorer_cli, "status_diff_rows", lambda **_kwargs: ([], []))
    monkeypatch.setattr(scorer_cli, "_attach_engine_cache_summary", lambda *_: None)
    monkeypatch.setattr(
        scorer_cli, "format_nasa9_fit_comparison_stratum", lambda report, _data: report
    )
    monkeypatch.setattr(
        scorer_cli, "nasa9_fit_comparison_report_data", lambda values: tuple(values)
    )
    monkeypatch.setattr(
        scorer_cli,
        "normalize_species_filters",
        lambda _context, queries: ("SiO",) if queries else (),
    )

    def empty_compilation(_context, path, **_kwargs):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")

    monkeypatch.setattr(
        scorer_cli, "_write_compilation_comparisons_jsonl", empty_compilation
    )
    def score_fixture(context, *, _stream=None, engines=None, **filters):
        selected = rows
        if filters.get("limit") is not None:
            selected = selected[: filters["limit"]]
        work_id = filters.get("work_id")
        rail = filters.get("rail")
        species = filters.get("species_formulas") or ()
        selected = [
            row
            for row in selected
            if (not work_id or row["work_id"] == work_id)
            and (rail is None or row["rail"] == rail.value)
            and (
                not species
                or row["candidate_observation"]["identity"]["species"]["formula"]
                in species
            )
        ]
        for row in selected:
            _stream.append_payload_line(
                json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
            )
        _stream.finalize(context=context, engines=engines)

    monkeypatch.setattr(score_module, "_score_store_with_decisions", score_fixture)

    def run(name: str, *filters: str) -> dict[str, object]:
        root = tmp_path / name
        battery = root / "data" / "battery"
        battery.mkdir(parents=True)
        context = ScoreContext({}, {}, {}, root=root)
        monkeypatch.setattr(scorer_cli, "load_score_context", lambda _root=None, *, sources=None: context)
        assert scorer_cli.main(
            [
                "--root",
                str(root),
                "--engine-cache",
                str(root / "engine-cache.sqlite"),
                "--engines",
                Engine.INTERNAL_ANALYTICAL.value,
                *filters,
            ]
        ) == 0
        parsed_filters = scorer_cli._scoring_filter_record(
            engines=engines,
            rail=(Rail.VAPOUR if "--rail" in filters else None),
            work_id=("work-1" if "--work" in filters else None),
            limit=(int(filters[filters.index("--limit") + 1]) if "--limit" in filters else None),
            species_formulas=(("SiO",) if "--species" in filters else ()),
        )
        output = scorer_cli._scoring_output_directory(
            root, parsed_filters, subset=scorer_cli._is_subset_run(parsed_filters)
        )
        return json.loads((output / "score-summary.json").read_text(encoding="utf-8"))

    limit_n = run("limit-n", "--limit", "3")
    limit_n_plus_one = run("limit-n-plus-one", "--limit", "4")
    work_filtered = run("work-filter", "--work", "work-1")
    rail_filtered = run("rail-filter", "--rail", Rail.VAPOUR.value)
    species_filtered = run("species-filter", "--species", "SiO")

    for summary in (
        limit_n,
        limit_n_plus_one,
        work_filtered,
        rail_filtered,
        species_filtered,
    ):
        assert summary["reality_panels"] == {
            "panel_id": "reality-panel-v1",
            "omitted": "row_filter_active",
        }


def test_complete_engine_subset_publishes_panel_locally_and_with_studio_flag(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import reality_panel
    source = "synthetic-independent-source"
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                source, "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda *_args: frozenset({source}),
    )
    rows = [
        _row(source, f"{source}::engine-subset-{index}", value=f"0.{index}")
        for index in range(1, 4)
    ]
    stamp = {
        "kind": "battery_store_stamp",
        "residual_format": 2,
        "revision": "fixture",
        "rows_in": 3,
        "observations": 3,
        "works": 1,
        "experiments": 3,
        "queue": 0,
        "hard_issues": 0,
    }
    engines = (Engine.INTERNAL_ANALYTICAL,)
    monkeypatch.setattr(score_module, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(scorer_cli, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(scorer_cli, "load_residuals_stamp", lambda _path: stamp)
    monkeypatch.setattr(scorer_cli, "emit_store_stamp_mismatch_warning", lambda *_: None)
    monkeypatch.setattr(scorer_cli, "load_legacy_score_rows", lambda _root=None: ())
    monkeypatch.setattr(scorer_cli, "status_diff_rows", lambda **_kwargs: ([], []))
    monkeypatch.setattr(scorer_cli, "_attach_engine_cache_summary", lambda *_: None)
    monkeypatch.setattr(
        scorer_cli, "format_nasa9_fit_comparison_stratum", lambda report, _data: report
    )
    monkeypatch.setattr(
        scorer_cli, "nasa9_fit_comparison_report_data", lambda values: tuple(values)
    )

    def empty_compilation(_context, path, **_kwargs):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")

    monkeypatch.setattr(
        scorer_cli, "_write_compilation_comparisons_jsonl", empty_compilation
    )

    def score_fixture(context, *, _stream=None, engines=None, **_filters):
        for row in rows:
            _stream.append_payload_line(
                json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
            )
        _stream.finalize(context=context, engines=engines)

    monkeypatch.setattr(score_module, "_score_store_with_decisions", score_fixture)
    monkeypatch.setattr(engine_cache, "_engine_cache_path_scope_state", lambda: None)
    monkeypatch.setattr(engine_cache, "engine_cache_counters", lambda reset=False: {})
    monkeypatch.setattr(engine_cache, "engine_cache_runtime_identities", lambda *, reset=False: {})
    monkeypatch.setattr(scorer_cli, "_studio_host", lambda: "studio-host")
    monkeypatch.setattr(
        scorer_cli, "_run_studio", lambda *_args, **_kwargs: ("studio-host", None, None)
    )

    def run(
        name: str,
        *,
        studio: bool,
        host: str,
        selected_engines=engines,
    ) -> tuple[dict, str]:
        root = tmp_path / name
        battery = root / "data" / "battery"
        battery.mkdir(parents=True)
        monkeypatch.setattr(
            scorer_cli,
            "load_score_context",
            lambda _root=None, *, sources=None: ScoreContext({}, {}, {}, root=root),
        )
        monkeypatch.setattr(scorer_cli.socket, "gethostname", lambda: host)
        argv = [
            "--root",
            str(root),
            "--engine-cache",
            str(root / "engine-cache.sqlite"),
            "--engines",
            ",".join(engine.value for engine in selected_engines),
        ]
        if studio:
            argv.append("--studio")
        assert scorer_cli.main(argv) == 0
        filters = scorer_cli._scoring_filter_record(
            engines=selected_engines,
            rail=None,
            work_id=None,
            limit=None,
            species_formulas=(),
        )
        output = scorer_cli._scoring_output_directory(
            root, filters, subset=scorer_cli._is_subset_run(filters)
        )
        summary = json.loads((output / "score-summary.json").read_text(encoding="utf-8"))
        report = (output / "score-report.md").read_text(encoding="utf-8")
        return summary, report

    local_summary, local_report = run("local-subset", studio=False, host="laptop")
    studio_summary, studio_report = run(
        "studio-subset", studio=True, host="studio-host"
    )
    assert local_summary["reality_panels"] is not None
    assert studio_summary["reality_panels"] == local_summary["reality_panels"]
    assert "## Reality panel: reality-panel-v1" in local_report
    assert _reality_panel_section(studio_report) == _reality_panel_section(
        local_report
    )

    mixed_summary, mixed_report = run(
        "mixed-studio-subset",
        studio=True,
        host="laptop",
        selected_engines=(Engine.ALPHAMELTS, Engine.INTERNAL_ANALYTICAL),
    )
    assert mixed_summary["reality_panels"] == {
        "panel_id": "reality-panel-v1",
        "omitted": "partial_run",
    }
    assert "Panel omitted: partial_run." in mixed_report


def test_typed_score_store_slices_cannot_reuse_full_ledger_panel(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import reality_panel
    source = "synthetic-independent-source"
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                source, "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda *_args: frozenset({source}),
    )
    work = F.work()
    experiment = F.tabulation_experiment(work_id=work.work_id)
    observations = tuple(
        F.observation(
            f"{source}::typed-slice-{index}",
            experiment.experiment_id,
            F.psat_identity("Na"),
            Decimal("1000"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id=source,
        )
        for index in range(1, 6)
    )
    battery = tmp_path / "data" / "battery"
    battery.mkdir(parents=True)
    context = ScoreContext(
        {work.work_id: work},
        {experiment.experiment_id: experiment},
        {row.observation_id: row for row in observations},
        root=tmp_path,
    )
    engine = Engine.INTERNAL_ANALYTICAL

    def predict(engine, observation, *, handles, experiment):
        return score_module.EnginePrediction(
            engine=engine,
            channel=engine.value,
            execution=score_module.Execution(
                state=ExecutionState.PRODUCED, call_evidence="typed-slice-test"
            ),
            value=Decimal("1200"),
            unit=score_module.QUANTITY_UNITS[Quantity.P_SAT],
            identity=observation.identity,
        )

    full_residuals, full_candidates = score_module.score_store(
        context, engines=(engine,), predict=predict
    )
    assert len(full_residuals) == 5
    monkeypatch.setattr(
        score_module,
        "derive_store_stamp",
        lambda _root=None: {
            "kind": "battery_store_stamp",
            "residual_format": 2,
            "revision": "typed-slice-fixture",
            "rows_in": 5,
            "observations": 5,
            "works": 1,
            "experiments": 1,
            "queue": 0,
            "hard_issues": 0,
        },
    )
    ledger_path = battery / "residuals.jsonl"
    score_module.write_residuals_jsonl(
        full_residuals,
        full_candidates,
        ledger_path,
        root=score_module.REPO_ROOT,
        catalog=context.observations,
    )
    full_payloads = tuple(
        score_module._ResidualRowsPayloadView(full_residuals, context)
    )
    panel = reality_panel_report_payloads(
        full_payloads, observations=context.observations, engines=(engine,)
    )
    assert panel is not None
    sidecar = battery / "reality-panels.json"
    write_reality_panel_report(sidecar, panel)
    assert load_reality_panel_report(sidecar) is not None

    for limit in (3, 4):
        selected, _candidates = score_module.score_store(
            context, engines=(engine,), limit=limit, predict=predict
        )
        assert len(selected) == limit
        payload_rows = tuple(
            score_module._ResidualRowsPayloadView(selected, context)
        )
        assert type(payload_rows) is tuple
        summary_path = battery / f"typed-summary-{limit}.json"
        score_module.write_headline_summary_from_payloads_json(
            payload_rows[:limit],
            summary_path,
            engines=(engine,),
            observations=context.observations,
        )
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        assert summary["reality_panels"] == {
            "panel_id": "reality-panel-v1",
            "omitted": "row_filter_active",
        }


def test_legacy_leaderboard_and_report_only_slices_omit_panel_without_sidecar(
    tmp_path: Path, monkeypatch
) -> None:
    source = "synthetic-independent-source"
    _use_synthetic_independent_source(monkeypatch, source)
    sentinel_values = (
        "-0.123456789",
        "0.234567891",
        "-0.345678912",
        "0.456789123",
    )
    rows = [
        _row(source, f"{source}::legacy-slice-{index}", value=value)
        for index, value in enumerate(sentinel_values, start=1)
    ]
    for selected in (rows[:3], rows[:4]):
        result = leaderboard(selected, feedstock="all", level="row", limit=10)
        rendered = json.dumps(result, sort_keys=True)
        assert result["reality_panels"] == {
            "panel_id": "reality-panel-v1",
            "omitted": "partial_run",
        }
        for index, value in enumerate(sentinel_values, start=1):
            assert f"legacy-slice-{index}" not in rendered
            assert value not in rendered

    stamp = {
        "kind": "battery_store_stamp",
        "residual_format": 2,
        "revision": "legacy-slice-fixture",
        "rows_in": 4,
        "observations": 4,
        "works": 1,
        "experiments": 1,
        "queue": 0,
        "hard_issues": 0,
    }
    monkeypatch.setattr(score_module, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(scorer_cli, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(scorer_cli, "load_legacy_score_rows", lambda _root=None: ())
    monkeypatch.setattr(scorer_cli, "status_diff_rows", lambda **_kwargs: ([], []))
    monkeypatch.setattr(scorer_cli, "_attach_engine_cache_summary", lambda *_: None)
    monkeypatch.setattr(
        scorer_cli, "format_nasa9_fit_comparison_stratum", lambda report, _data: report
    )
    monkeypatch.setattr(
        scorer_cli, "nasa9_fit_comparison_report_data", lambda values: tuple(values)
    )

    for count in (3, 4):
        root = tmp_path / f"legacy-report-only-{count}"
        battery = root / "data" / "battery"
        battery.mkdir(parents=True)
        residuals = battery / "residuals.jsonl"
        residuals.write_text(
            json.dumps(stamp)
            + "\n"
            + "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows[:count]),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            scorer_cli,
            "load_score_context",
            lambda _root=None, *, sources=None, root=root: ScoreContext({}, {}, {}, root=root),
        )
        assert scorer_cli.main(
            ["--root", str(root), "--report-only", "--engines", "internal-analytical"]
        ) == 0
        summary = json.loads((battery / "score-summary.json").read_text(encoding="utf-8"))
        report = (battery / "score-report.md").read_text(encoding="utf-8")
        assert summary["reality_panels"] == {
            "panel_id": "reality-panel-v1",
            "omitted": "partial_run",
        }
        assert "Panel omitted: partial_run." in report
        assert not (battery / "reality-panels.json").exists()
        for index, value in enumerate(sentinel_values, start=1):
            assert f"legacy-slice-{index}" not in report + json.dumps(summary)
            assert value not in report + json.dumps(summary)


def test_recovery_before_heldout_result_omits_three_contributor_panel(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import score_run
    from simulator.battery import reality_panel

    source = "kems-023-demaria-1973"
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset({source})
    )
    rows = [
        _row(source, f"{source}::recovered-{index}", value=value)
        for index, value in enumerate(("0.11", "0.22", "0.44"), start=1)
    ]
    complete_panel = reality_panel_report_payloads(
        rows, observations={}, engines=(Engine.INTERNAL_ANALYTICAL,)
    )
    assert complete_panel is not None
    assert complete_panel["classes"]["independent"]["n_numeric"] == 3

    context = ScoreContext({}, {}, {}, root=tmp_path)
    store_stamp = {
        "kind": "battery_store_stamp",
        "residual_format": 2,
        "revision": "fixture",
        "rows_in": 3,
        "observations": 3,
        "works": 1,
        "experiments": 1,
        "queue": 0,
        "hard_issues": 0,
    }
    shard_path = tmp_path / "failed-shard.jsonl"
    shard = score_module._ResidualJsonlStream(
        shard_path,
        root=tmp_path,
        store_stamp=store_stamp,
        sort_on_finalize=False,
    )
    shard_header = shard.partial_path.read_bytes()
    shard.close()
    held_out_reference = str(rows[2]["reference"])

    def recover_held_out_result(_context, *, _stream=None, **_kwargs):
        _stream.append_payload_line(
            json.dumps(rows[2], sort_keys=True, separators=(",", ":")).encode(),
            sort_order=(held_out_reference, 0, 0, 0),
        )
        return (), {}, []

    monkeypatch.setattr(
        score_module, "_score_store_with_decisions", recover_held_out_result
    )
    recovered = score_run._materialize_failed_score_shard(
        (
            0,
            Engine.INTERNAL_ANALYTICAL,
            (held_out_reference,),
            str(shard_path),
            str(tmp_path),
        ),
        score_run._ScoreShardResult(failure="RuntimeError: simulated shard failure"),
        SimpleNamespace(
            context=context,
            refs=(SimpleNamespace(observation_id=held_out_reference),),
        ),
        expected_header=shard_header,
        store_stamp=store_stamp,
        predict=None,
    )
    assert recovered.row_count == 1
    assert recovered.partial_path is not None
    recovered_lines = Path(recovered.partial_path).read_bytes().splitlines()
    assert len(recovered_lines) == 2

    prepared = SimpleNamespace(
        context=context,
        refs=(SimpleNamespace(observation_id=held_out_reference),),
        engine_set=(Engine.INTERNAL_ANALYTICAL,),
        series_point_counts={},
    )
    monkeypatch.setattr(score_module, "_prepare_score_run", lambda *_a, **_k: prepared)
    monkeypatch.setattr(
        score_module,
        "_partition_score_refs",
        lambda refs, *, workers: ((prepared.refs[0],),),
    )
    monkeypatch.setattr(score_run, "_score_fork_blockers", lambda **_kwargs: ())
    monkeypatch.setattr(
        score_run, "_report_selected_species_count", lambda *_args: None
    )
    monkeypatch.setattr(
        score_module,
        "supervised_process_map",
        lambda *_args, **_kwargs: [
            score_run._ScoreShardResult(failure="RuntimeError: simulated shard failure")
        ],
    )
    monkeypatch.setattr(
        score_run,
        "_materialize_failed_score_shard",
        lambda *_args, **_kwargs: recovered,
    )
    monkeypatch.setattr(
        engine_cache, "_engine_cache_path_scope_state", lambda: None
    )
    monkeypatch.setattr(engine_cache, "engine_cache_counters", lambda reset=False: {})
    monkeypatch.setattr(engine_cache, "engine_cache_runtime_identities", lambda *, reset=False: {})
    monkeypatch.setattr(
        score_module, "derive_store_stamp", lambda _root=None: store_stamp
    )

    written, metadata = score_run._score_store_to_jsonl(
        context,
        tmp_path / "recovered-score.jsonl",
        root=tmp_path,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        workers=2,
    )
    assert written == 0
    assert metadata.aggregate is not None
    assert metadata.aggregate.reality_panel == {
        "panel_id": "reality-panel-v1",
        "omitted": "partial_run",
    }


def test_panel_sidecar_is_rejected_when_its_ledger_digest_does_not_match(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import reality_panel
    source = "synthetic-independent-source"
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (reality_panel.RealityPanelSource(source, "independent", "synthetic fixture"),),
    )
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset({source})
    )
    resolver = reality_panel._build_identity_resolver({}, identity_index={})
    monkeypatch.setattr(leaderboard_module, "_default_panel_identity_resolver", lambda **_kwargs: resolver)
    stamp_a = {
        "kind": "battery_store_stamp",
        "residual_format": 2,
        "revision": "engine-a",
        "rows_in": 0,
        "observations": 0,
        "works": 0,
        "experiments": 0,
        "queue": 0,
        "hard_issues": 0,
    }
    stamp_b = {**stamp_a, "revision": "engine-b"}
    root = tmp_path / "ledger-mismatch"
    battery = root / "data" / "battery"
    battery.mkdir(parents=True)
    ledger_a = battery / "residuals.jsonl"
    panel_rows_a = [
        _row(source, f"{source}::engine-a-{index}", value=f"0.{index + 3}")
        for index in range(1, 4)
    ]
    ledger_a.write_text(
        json.dumps(stamp_a)
        + "\n"
        + "".join(json.dumps(row, sort_keys=True) + "\n" for row in panel_rows_a),
        encoding="utf-8",
    )
    battery_b = tmp_path / "engine-b-battery"
    battery_b.mkdir()
    ledger_b = battery_b / "residuals.jsonl"
    panel_rows = [
        _row(source, f"{source}::engine-b-{index}", value=f"0.{index}")
        for index in range(1, 4)
    ]
    ledger_b.write_text(
        json.dumps(stamp_b)
        + "\n"
        + "".join(json.dumps(row, sort_keys=True) + "\n" for row in panel_rows),
        encoding="utf-8",
    )
    sidecar_b = battery_b / "reality-panels.json"
    panel = reality_panel_report_payloads(
        panel_rows, observations={}, engines=(Engine.INTERNAL_ANALYTICAL,)
    )
    assert panel is not None
    write_reality_panel_report(sidecar_b, panel)
    sidecar_bytes = sidecar_b.read_bytes()

    missing_battery = tmp_path / "missing-digest-battery"
    missing_battery.mkdir()
    (missing_battery / "residuals.jsonl").write_bytes(ledger_b.read_bytes())
    missing_payload = json.loads(sidecar_bytes)
    missing_payload.pop("ledger_sha256")
    missing_field_sidecar = missing_battery / "reality-panels.json"
    missing_field_sidecar.write_text(json.dumps(missing_payload), encoding="utf-8")
    assert load_reality_panel_report(missing_field_sidecar) is None
    sidecar = battery / "reality-panels.json"
    sidecar.write_bytes(sidecar_bytes)
    assert leaderboard(
        panel_rows_a,
        reality_panel_path=sidecar,
        feedstock="all",
        level="row",
        limit=10,
    )["reality_panels"] == {
        "panel_id": "reality-panel-v1",
        "omitted": "partial_run",
    }
    assert leaderboard(
        score_module._ResidualJsonlRows(ledger_a),
        reality_panel_path=sidecar_b,
        feedstock="all",
        level="row",
        limit=10,
    )["reality_panels"] == {
        "panel_id": "reality-panel-v1",
        "omitted": "row_filter_active",
    }
    assert leaderboard(
        score_module.load_residuals_jsonl(ledger_b),
        reality_panel_path=sidecar_b,
        feedstock="all",
        level="row",
        limit=10,
    )["reality_panels"] == panel

    context = ScoreContext({}, {}, {}, root=root)
    monkeypatch.setattr(score_module, "derive_store_stamp", lambda _root=None: stamp_a)
    monkeypatch.setattr(scorer_cli, "derive_store_stamp", lambda _root=None: stamp_a)
    monkeypatch.setattr(scorer_cli, "load_score_context", lambda _root=None, *, sources=None: context)
    monkeypatch.setattr(scorer_cli, "load_residuals_stamp", lambda _path: stamp_a)
    monkeypatch.setattr(
        scorer_cli, "emit_store_stamp_mismatch_warning", lambda *_args: None
    )
    monkeypatch.setattr(scorer_cli, "load_legacy_score_rows", lambda _root=None: ())
    monkeypatch.setattr(scorer_cli, "status_diff_rows", lambda **_kwargs: ([], []))
    monkeypatch.setattr(scorer_cli, "_attach_engine_cache_summary", lambda *_args: None)
    monkeypatch.setattr(
        scorer_cli, "format_nasa9_fit_comparison_stratum", lambda report, _data: report
    )
    monkeypatch.setattr(
        scorer_cli, "nasa9_fit_comparison_report_data", lambda rows: tuple(rows)
    )
    monkeypatch.setattr(
        scorer_cli,
        "_write_compilation_comparisons_jsonl",
        lambda _context, path, **_kwargs: path.write_text("", encoding="utf-8"),
    )

    assert scorer_cli.main(
        ["--root", str(root), "--report-only", "--engines", "internal-analytical"]
    ) == 0
    report_only_summary = json.loads(
        (battery / "score-summary.json").read_text(encoding="utf-8")
    )
    assert report_only_summary["reality_panels"] == {
        "panel_id": "reality-panel-v1",
        "omitted": "partial_run",
    }
    assert sidecar.exists()
    assert load_reality_panel_report(sidecar) is None

    archived_sidecar = tmp_path / "engine-b-sidecar.json"
    archived_sidecar.write_bytes(sidecar_bytes)
    archive_path = tmp_path / "ledger-a-with-engine-b-panel.tgz"
    with tarfile.open(archive_path, "w:gz") as archive:
        archive.add(ledger_a, arcname="data/battery/residuals.jsonl")
        archive.add(archived_sidecar, arcname="data/battery/reality-panels.json")
    leaderboard_path = battery / "ledger-mismatch-leaderboard.json"
    assert main(
        [
            "--archive",
            str(archive_path),
            "--feedstock",
            "all",
            "--format",
            "json",
            "--out",
            str(leaderboard_path),
        ]
    ) == 0
    archive_result = json.loads(leaderboard_path.read_text(encoding="utf-8"))
    assert archive_result["reality_panels"] == {
        "panel_id": "reality-panel-v1",
        "omitted": "partial_run",
    }


def test_single_independent_proxy_is_absent_from_every_leaderboard_output(
    monkeypatch, fresh_default_panel_identity_resolver
) -> None:
    source = "synthetic-independent-source"
    _use_synthetic_independent_source(monkeypatch, source)
    proxy = _row(source, f"{source}::synthetic-independent-proxy", value="-0.54321")
    proxy["notices"] = [
        {
            "kind": "composition_from_sample_catalog",
            "reason": "composition_from_other_laboratory: synthetic test",
        }
    ]
    rows = [proxy]

    result, panel = _leaderboard_with_panel_report(
        rows, feedstock="all", level="row", limit=10
    )
    public_result = leaderboard(rows, feedstock="all", level="row", limit=10)
    markdown = _markdown(result, reality_panel=panel)
    ranked_csv = _csv_text(result)
    panel_csv = "" if panel is None else _reality_panel_csv_text(panel)

    for output in (
        json.dumps(public_result),
        _json_text(public_result),
        markdown,
        ranked_csv,
        panel_csv,
    ):
        assert "synthetic-independent-proxy" not in output
        assert "-0.54321" not in output
    assert public_result["rows"] == []
    assert public_result["total"] == 0
    assert "rms_dex" not in ranked_csv.splitlines()[1]
    assert "reality_panels" not in ranked_csv


def test_leaderboard_uses_candidate_request_for_held_out_source_attribution(
    monkeypatch,
) -> None:
    source = "synthetic-independent-source"
    observation_id = "synthetic-independent-observation"
    _use_synthetic_independent_source(
        monkeypatch, source, observation_id=observation_id
    )
    row = _row(source, observation_id, value="-0.54321")
    row.pop("source_id")
    row.pop("candidate_observation")
    row.pop("reference")
    row["candidate_request"] = {
        "engine": "internal-analytical",
        "observation_id": observation_id,
    }

    result = leaderboard([row], feedstock="all", level="row", limit=10)

    assert result["rows"] == []
    assert result["reality_panels"] == {
        "panel_id": "reality-panel-v1",
        "omitted": "partial_run",
    }


def test_archive_without_sidecar_has_no_panel_csv(
    tmp_path: Path, monkeypatch
) -> None:
    source = "synthetic-independent-source"
    _use_synthetic_independent_source(monkeypatch, source)
    row = _row(source, f"{source}::synthetic-independent-proxy", value="-0.54321")
    residuals = tmp_path / "residuals.jsonl"
    residuals.write_text(
        json.dumps({"kind": "battery_store_stamp", "residual_format": 2, "revision": "synthetic"})
        + "\n"
        + json.dumps(row)
        + "\n",
        encoding="utf-8",
    )
    archive = tmp_path / "battery.tgz"
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(residuals, arcname="data/battery/residuals.jsonl")
    csv_path = tmp_path / "leaderboard.csv"

    assert main(
        [
            "--archive",
            str(archive),
            "--feedstock",
            "all",
            "--format",
            "csv",
            "--out",
            str(csv_path),
        ]
    ) == 0

    assert csv_path.is_file()
    panel_path = tmp_path / "leaderboard-reality-panels.csv"
    assert not panel_path.exists()
    ranked_csv = csv_path.read_text(encoding="utf-8")
    assert ranked_csv.splitlines()[1].split(",") == [
        "rank",
        "observation_id",
        "source",
        "rail",
        "species",
        "engine",
        "T_K",
        "observed",
        "predicted",
        "residual",
        "unit",
        "flags",
    ]
    assert "-0.54321" not in ranked_csv
    json_path = tmp_path / "leaderboard.json"
    assert main(
        [
            "--archive",
            str(archive),
            "--feedstock",
            "all",
            "--format",
            "json",
            "--out",
            str(json_path),
        ]
    ) == 0
    assert json.loads(json_path.read_text(encoding="utf-8"))["reality_panels"] == {
        "panel_id": "reality-panel-v1",
        "omitted": "partial_run",
    }


def test_archive_ignores_sibling_panel_sidecar_without_embedded_member(
    tmp_path: Path, monkeypatch
) -> None:
    source = "synthetic-independent-source"
    _use_synthetic_independent_source(monkeypatch, source)
    row = _row(source, f"{source}::synthetic-independent-proxy", value="-0.54321")
    residuals = tmp_path / "residuals.jsonl"
    residuals.write_text(
        json.dumps({"kind": "battery_store_stamp", "residual_format": 2, "revision": "synthetic"})
        + "\n"
        + json.dumps(row)
        + "\n",
        encoding="utf-8",
    )
    archive = tmp_path / "battery.tgz"
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(residuals, arcname="data/battery/residuals.jsonl")
    sibling_panel = tmp_path / "reality-panels.json"
    sibling_panel.write_text(
        json.dumps(
            {
                "panel_id": "reality-panel-v1",
                "classes": {},
                "headline_rows": [],
                "ledger_sha256": hashlib.sha256(residuals.read_bytes()).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    output = tmp_path / "leaderboard.json"

    assert main(
        [
            "--archive",
            str(archive),
            "--feedstock",
            "all",
            "--format",
            "json",
            "--out",
            str(output),
        ]
    ) == 0

    assert json.loads(output.read_text(encoding="utf-8"))["reality_panels"] == {
        "panel_id": "reality-panel-v1",
        "omitted": "partial_run",
    }


def test_leaderboard_validates_panel_against_the_ranked_ledger_read_once(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    from simulator.battery import reality_panel
    source_id = "synthetic-independent-source"
    monkeypatch.setattr(
        reality_panel, "load_reality_panel",
        lambda: (reality_panel.RealityPanelSource(source_id, "independent", "synthetic fixture"),),
    )
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset({source_id})
    )
    resolver = reality_panel._build_identity_resolver({}, identity_index={})
    monkeypatch.setattr(leaderboard_module, "_default_panel_identity_resolver", lambda **_kwargs: resolver)
    battery = tmp_path / "data" / "battery"
    battery.mkdir(parents=True)
    ledger = battery / "residuals.jsonl"
    row = _row(source_id, "synthetic-observation")
    ledger.write_text('{"kind":"battery_store_stamp","residual_format":2}\n' + json.dumps(row, sort_keys=True) + "\n", encoding="utf-8")
    panel = {
        "panel_id": "reality-panel-v1",
        "classes": {},
        "headline_rows": [],
    }
    write_reality_panel_report(battery / "reality-panels.json", panel)

    open_count = 0
    open_original = leaderboard_module._open_residual_jsonl

    @contextmanager
    def counted_open(path: Path):
        nonlocal open_count
        open_count += 1
        with open_original(path) as source:
            yield source

    monkeypatch.setattr(leaderboard_module, "_open_residual_jsonl", counted_open)
    assert main(
        ["--archive", str(ledger), "--feedstock", "all", "--format", "json"]
    ) == 0
    output = json.loads(capsys.readouterr().out)

    assert open_count == 1
    assert output["reality_panels"] == panel


def test_two_independent_rows_suppress_singleton_unflagged_rms(monkeypatch) -> None:
    from simulator.battery import reality_panel

    source = "synthetic-independent-source"
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                source, "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda *_args: frozenset({source}),
    )
    resolver = reality_panel._build_identity_resolver({}, identity_index={})
    flagged = _row(source, f"{source}::synthetic-flagged", value="-0.9")
    flagged["notices"] = [
        {
            "kind": "composition_from_sample_catalog",
            "reason": "composition_from_other_laboratory: synthetic test",
        }
    ]
    unflagged = _row(source, f"{source}::synthetic-unflagged", value="0.2")
    result, _omitted = _leaderboard_with_panel_report(
        [flagged, unflagged],
        feedstock="all",
        level="group",
        limit=10,
        resolver=resolver,
    )
    panel = reality_panel_report_payloads(
        [flagged, unflagged], observations={}, resolver=resolver, engines=()
    )

    assert panel is not None
    aggregates = [
        row
        for row in panel["headline_rows"]
        if row["exposure_class"] == "independent"
    ]
    assert aggregates
    assert all(row["rms_dex"] is None for row in aggregates)
    assert all(row["suppressed"] == "n<3" for row in aggregates)
    assert "suppressed: n<3" in _markdown(result, reality_panel=panel)
    assert "n<3" in _reality_panel_csv_text(panel)


def test_two_independent_dex_rows_stay_suppressed_with_three_numeric_rows(
    monkeypatch,
) -> None:
    from simulator.battery import reality_panel

    source = "kems-023-demaria-1973"
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset({source})
    )
    rows = [
        _row(source, f"{source}::synthetic-dex-1"),
        _row(source, f"{source}::synthetic-dex-2"),
        _row(source, f"{source}::synthetic-non-dex"),
    ]
    rows[-1]["numeric"]["operation"] = "ratio"

    panel = reality_panel_report_payloads(
        rows, observations={}, engines=()
    )

    assert panel is not None
    aggregates = [
        row
        for row in panel["headline_rows"]
        if row["exposure_class"] == "independent"
    ]
    assert aggregates
    assert all(row["rms_dex"] is None for row in aggregates)
    assert all(row["suppressed"] == "n<3" for row in aggregates)


def test_public_headline_pins_green_infinite_band_width_bytes() -> None:
    row = _row("public-source", "public-infinite-band", value="0.25")
    row["numeric"]["decision_band"] = {"unit": "dimensionless", "value": "Infinity"}
    engine = Engine.INTERNAL_ANALYTICAL
    payload_record = next(
        record
        for record in score_module._headline_payloads(
            [row], (engine,), tier="compilation"
        )
        if record["tier"] == "compilation" and record["rail"] == "vapour"
    )
    assert json.dumps(payload_record, sort_keys=True).encode("utf-8") == (
        b'{"band_width_dex": "Infinity", "data_scatter_ratio": "0E-1000026", '
        b'"decision_strata": [], "engine": "internal-analytical", '
        b'"match_rate": 1.0, "match_rate_label": "band membership", '
        b'"median_abs_dex": "0.25", "median_dex": "0.25", "n": 1, '
        b'"n_candidates": 1, "n_definitional": 0, "n_inside_band": 1, '
        b'"n_match": 1, '
        b'"n_no_band": 0, "n_refused": 0, "n_score_eligible": 0, '
        b'"n_scored": 1, "rail": "vapour", "rms_dex": "0.25", '
        b'"rms_over_band": "0E-1000026", "tier": "compilation"}'
    )


def test_leaderboard_reads_scorer_panel_from_verified_sidecar(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import reality_panel

    source = "synthetic-independent-source"

    _use_synthetic_independent_source(monkeypatch, source)
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset({source})
    )
    rows = [
        _row(source, f"{source}::synthetic-1", value="0.2"),
        _row(source, f"{source}::synthetic-2", value="0.3"),
        _row(source, f"{source}::synthetic-3", value="0.4"),
        _row(
            source,
            f"{source}::synthetic-refusal",
            status="refused",
        ),
    ]
    scorer_panel = reality_panel_report_payloads(rows, observations={}, engines=())
    assert scorer_panel is not None
    battery = tmp_path / "data" / "battery"
    battery.mkdir(parents=True)
    ledger = battery / "residuals.jsonl"
    ledger.write_text(
        '{"kind":"battery_store_stamp","residual_format":2}\n'
        + "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )
    sidecar = battery / "reality-panels.json"
    write_reality_panel_report(sidecar, scorer_panel)
    leaderboard_result = leaderboard(
        rows,
        reality_panel_path=sidecar,
        feedstock="all",
        level="row",
        limit=10,
    )

    assert leaderboard_result["reality_panels"] == scorer_panel
    assert scorer_panel["classes"]["independent"]["refusal_counts"] == {
        "identity_unknown:fO2_Pa": 1
    }


def test_three_valid_independent_rows_report_shared_band_statistics(
    monkeypatch,
) -> None:
    from simulator.battery import reality_panel

    source = "kems-023-demaria-1973"
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset({source})
    )
    rows = []
    for index, value in enumerate(("0.1", "0.2", "0.3"), start=1):
        row = _row(source, f"{source}::same-band-{index}", value=value)
        row["score_eligible"] = True
        row["numeric"]["decision_band"] = {
            "unit": "dimensionless",
            "value": "0.3",
        }
        rows.append(row)

    panel = reality_panel_report_payloads(rows, observations={}, engines=())

    assert panel is not None
    aggregate = next(
        row
        for row in panel["headline_rows"]
        if row["exposure_class"] == "independent"
    )
    assert aggregate["n"] == 3
    assert aggregate["n_banded"] == 3
    assert aggregate["band_width_dex"] == "0.3"
    assert aggregate["mean_dex"] == "0.2"
    assert "median_dex" not in aggregate
    assert "median_abs_dex" not in aggregate
    assert aggregate["rms_over_band"] is not None
    assert aggregate["match_rate"] == 1.0


def test_headline_contributor_validation_runs_only_for_panel_aggregates(
    monkeypatch,
) -> None:
    row = _row("public-source", "public-non-dex-headline")
    row["numeric"]["operation"] = "pressure"
    row["numeric"]["value"] = "invalid-decimal"
    original_as_decimal = score_module.as_decimal
    converted: list[object] = []

    def tracked_as_decimal(value):
        converted.append(value)
        return original_as_decimal(value)

    monkeypatch.setattr(score_module, "as_decimal", tracked_as_decimal)
    score_module._headline_payloads(
        [row], (Engine.INTERNAL_ANALYTICAL,), include_contributor_counts=False
    )
    assert converted == []

    score_module._headline_payloads(
        [row], (Engine.INTERNAL_ANALYTICAL,), include_contributor_counts=True
    )
    assert converted == ["invalid-decimal"]

    row["numeric"]["operation"] = "dex"
    row["numeric"]["value"] = "0.25"
    converted.clear()
    score_module._headline_payloads(
        [row], (Engine.INTERNAL_ANALYTICAL,), include_contributor_counts=False
    )
    assert converted == ["0.25"]

    converted.clear()
    score_module._headline_payloads(
        [row], (Engine.INTERNAL_ANALYTICAL,), include_contributor_counts=True
    )
    assert converted == ["0.25"]


def test_three_row_panel_survives_score_report_only_and_leaderboard_without_row_values(
    tmp_path: Path,
    monkeypatch,
    capsys,
    fresh_default_panel_identity_resolver,
) -> None:
    source = "synthetic-independent-source"
    residual_values = ("0.123456789", "-0.456789123", "0.987654321")
    predictions = ("1234567.89", "2345678.91", "3456789.12")
    rows = []
    for index, (residual, prediction) in enumerate(
        zip(residual_values, predictions), start=1
    ):
        row = _row(source, f"{source}::panel-sentinel-{index}", value=residual)
        row["key"] = (
            f"{source}::panel-sentinel-{index}::p_sat::vapour::"
            "internal-analytical"
        )
        row["score_eligible"] = True
        row["candidate_observation"]["value"]["point"] = prediction
        row["numeric"]["decision_band"] = {
            "unit": "dimensionless",
            "value": "0.30",
        }
        rows.append(row)
    page_rows = [
        *rows,
        _row("public-source", "public-page-row-1", value="0.01"),
        _row("public-source", "public-page-row-2", value="0.02"),
    ]
    _use_synthetic_independent_source(monkeypatch, source, rows=page_rows)
    page_n = leaderboard(page_rows, feedstock="all", level="row", limit=1)
    page_n_plus_one = leaderboard(
        page_rows, feedstock="all", level="row", limit=2
    )
    assert json.dumps(page_n["reality_panels"], sort_keys=True) == json.dumps(
        page_n_plus_one["reality_panels"], sort_keys=True
    )

    measured_rows = []
    for row in rows:
        measured_row = json.loads(json.dumps(row))
        measured_row["candidate_request"]["engine"] = "vaporock"
        measured_row["candidate_observation"]["engine"]["name"] = "vaporock"
        measured_row["key"] = measured_row["key"].replace(
            "::internal-analytical", "::vaporock"
        )
        measured_rows.append(measured_row)

    root = tmp_path / "score-root"
    battery = root / "data" / "battery"
    battery.mkdir(parents=True)
    context = ScoreContext({}, {}, {}, root=root)
    stamp = {
        "kind": "battery_store_stamp",
        "residual_format": 2,
        "revision": "fixture",
        "rows_in": 3,
        "observations": 3,
        "works": 1,
        "experiments": 1,
        "queue": 0,
        "hard_issues": 0,
    }
    monkeypatch.setattr(score_module, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(scorer_cli, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(scorer_cli, "load_score_context", lambda _root=None, *, sources=None: context)
    monkeypatch.setattr(scorer_cli, "load_residuals_stamp", lambda _path: stamp)
    monkeypatch.setattr(
        scorer_cli, "emit_store_stamp_mismatch_warning", lambda *_: None
    )
    monkeypatch.setattr(scorer_cli, "load_legacy_score_rows", lambda _root=None: ())
    monkeypatch.setattr(scorer_cli, "status_diff_rows", lambda **_kwargs: ([], []))
    monkeypatch.setattr(scorer_cli, "_attach_engine_cache_summary", lambda *_: None)
    monkeypatch.setattr(
        scorer_cli,
        "format_nasa9_fit_comparison_stratum",
        lambda report, _data: report,
    )
    monkeypatch.setattr(
        scorer_cli, "nasa9_fit_comparison_report_data", lambda rows: tuple(rows)
    )

    def empty_compilation_comparisons(_context, path, **_kwargs):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")

    monkeypatch.setattr(
        scorer_cli,
        "_write_compilation_comparisons_jsonl",
        empty_compilation_comparisons,
    )

    def score_fixture(score_context, path, *, root=None, engines=None, **_kwargs):
        stream = score_module._ResidualJsonlStream(
            path,
            root=root,
            observations=score_context.observations,
            identity_index=score_context._reality_panel_identity_index,
        )
        try:
            selected_rows = measured_rows if _kwargs.get("measured_only") else rows
            for row in selected_rows:
                stream.append_payload_line(
                    json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
                )
            stream.finalize(context=score_context, engines=engines)
            assert stream.report_aggregate is not None
            stream.report_aggregate.reality_panel = (
                {
                    "panel_id": "reality-panel-v1",
                    "omitted": "row_filter_active",
                }
                if _kwargs.get("measured_only")
                else reality_panel_report_payloads(
                    stream.panel_rows,
                    observations=score_context.observations,
                    engines=engines,
                )
            )
            metadata = SimpleNamespace(
                family_band_values=stream.band_values,
                headline_band_values=stream.headline_band_values,
                tier_band_values=stream.tier_band_values,
                aggregate=stream.report_aggregate,
                engine_cache_counters={},
                engine_cache_runtime_identities={},
                shard_failures=(),
                static_refusals=stream.static_refusals,
                selected_reference_count=0,
                selected_reference_ids=frozenset(),
            )
            return stream.count, metadata
        finally:
            stream.close()

    monkeypatch.setattr(scorer_cli, "_score_store_to_jsonl", score_fixture)
    engine_cache_path = root / "engine-cache.sqlite"
    assert scorer_cli.main(
        ["--root", str(root), "--engine-cache", str(engine_cache_path)]
    ) == 0
    sidecar_path = battery / "reality-panels.json"
    assert sidecar_path.is_file()
    score_report = (battery / "score-report.md").read_text(encoding="utf-8")
    scored_summary = (battery / "score-summary.json").read_text(encoding="utf-8")
    scored_sidecar = sidecar_path.read_text(encoding="utf-8")
    assert "ledger_sha256" in json.loads(scored_sidecar)
    expected_panel = load_reality_panel_report(sidecar_path)
    assert expected_panel is not None
    scored_residuals = (battery / "residuals.jsonl").read_bytes()

    assert scorer_cli.main(
        [
            "--root",
            str(root),
            "--engine-cache",
            str(engine_cache_path),
            "--report-only",
        ]
    ) == 0
    report_only = (battery / "score-report.md").read_text(encoding="utf-8")
    summary = (battery / "score-summary.json").read_text(encoding="utf-8")
    report_only_sidecar = sidecar_path.read_text(encoding="utf-8")
    assert json.loads(report_only_sidecar)["ledger_sha256"] == json.loads(
        scored_sidecar
    )["ledger_sha256"]

    direct_leaderboard = battery / "leaderboard-from-score-output.json"
    assert main(
        [
            "--archive",
            str(battery / "residuals.jsonl"),
            "--feedstock",
            "all",
            "--format",
            "json",
            "--out",
            str(direct_leaderboard),
        ]
    ) == 0
    assert json.loads(direct_leaderboard.read_text(encoding="utf-8"))[
        "reality_panels"
    ] == expected_panel

    compressed_ledger = battery / "residuals.jsonl.gz"
    with gzip.open(compressed_ledger, "wb") as compressed:
        compressed.write(scored_residuals)
    compressed_leaderboard = battery / "leaderboard-from-score-output-gzip.json"
    assert main(
        [
            "--archive",
            str(compressed_ledger),
            "--feedstock",
            "all",
            "--format",
            "json",
            "--out",
            str(compressed_leaderboard),
        ]
    ) == 0
    assert json.loads(compressed_leaderboard.read_text(encoding="utf-8"))[
        "reality_panels"
    ] == expected_panel

    monkeypatch.setattr(
        scorer_cli.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(stdout="fixture-head\n"),
    )
    assert scorer_cli.main(
        [
            "--root",
            str(root),
            "--engine-cache",
            str(engine_cache_path),
            "--engines",
            "vaporock",
            "--measured-headline",
        ]
    ) == 0
    measured_summary = (battery / "score-summary.json").read_text(encoding="utf-8")
    measured_report = (battery / "score-report.md").read_text(encoding="utf-8")
    assert json.loads(measured_summary)["reality_panels"] == {
        "panel_id": "reality-panel-v1",
        "omitted": "row_filter_active",
    }
    assert "Panel omitted: row_filter_active." in measured_report
    measured_ledger = (battery / "residuals.jsonl").read_bytes()
    measured_sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert measured_ledger == scored_residuals
    assert measured_sidecar != json.loads(scored_sidecar)
    assert measured_sidecar["ledger_sha256"] == hashlib.sha256(
        measured_ledger
    ).hexdigest()
    assert load_reality_panel_report(sidecar_path) == {
        "panel_id": "reality-panel-v1",
        "omitted": "row_filter_active",
    }

    public_before_measured = _row(
        "public-source", "public-before-measured", value="0.111"
    )
    changed_ledger = scored_residuals + (
        json.dumps(public_before_measured, sort_keys=True) + "\n"
    ).encode()
    (battery / "residuals.jsonl").write_bytes(changed_ledger)
    write_reality_panel_report(sidecar_path, expected_panel)
    stale_full_panel = sidecar_path.read_bytes()
    assert load_reality_panel_report(sidecar_path) == expected_panel
    assert scorer_cli.main(
        [
            "--root",
            str(root),
            "--engine-cache",
            str(engine_cache_path),
            "--engines",
            "vaporock",
            "--measured-headline",
        ]
    ) == 0
    assert (battery / "residuals.jsonl").read_bytes() == measured_ledger
    changed_run_panel = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert sidecar_path.read_bytes() != stale_full_panel
    assert changed_run_panel["ledger_sha256"] == hashlib.sha256(
        measured_ledger
    ).hexdigest()
    assert load_reality_panel_report(sidecar_path) == {
        "panel_id": "reality-panel-v1",
        "omitted": "row_filter_active",
    }
    (battery / "residuals.jsonl").write_bytes(scored_residuals)
    sidecar_path.write_text(scored_sidecar, encoding="utf-8")

    leaderboard_json = battery / "leaderboard.json"
    assert main(
        [
            "--archive",
            str(battery / "residuals.jsonl"),
            "--feedstock",
            "all",
            "--format",
            "json",
            "--out",
            str(leaderboard_json),
        ]
    ) == 0
    python_rows = score_module.load_residuals_jsonl(
        Path(battery / "residuals.jsonl")
    )
    python_result = leaderboard(
        python_rows,
        reality_panel_path=Path(battery / "reality-panels.json"),
        engine="openimcc",
        feedstock="all",
        level="row",
        order="best",
        limit=10,
    )
    python_markdown = _markdown(
        python_result, reality_panel=python_result["reality_panels"]
    )
    leaderboard_csv = battery / "leaderboard.csv"
    assert main(
        [
            "--archive",
            str(battery / "residuals.jsonl"),
            "--feedstock",
            "all",
            "--format",
            "csv",
            "--out",
            str(leaderboard_csv),
        ]
    ) == 0
    panel_csv = battery / "leaderboard-reality-panels.csv"
    leaderboard_markdown = battery / "leaderboard-report.md"
    assert main(
        [
            "--archive",
            str(battery / "residuals.jsonl"),
            "--feedstock",
            "all",
            "--format",
            "md",
            "--out",
            str(leaderboard_markdown),
        ]
    ) == 0
    leaderboard_data_json = battery / "leaderboard-report.json"
    artifacts = (
        battery / "residuals.jsonl",
        battery / "compilation-comparisons.jsonl",
        battery / "score-summary.json",
        battery / "score-report.md",
        battery / "score-history.jsonl",
        direct_leaderboard,
        compressed_leaderboard,
        leaderboard_json,
        leaderboard_csv,
        panel_csv,
        leaderboard_markdown,
        leaderboard_data_json,
    )
    assert all(path.is_file() for path in artifacts)
    assert json.loads(summary)["reality_panels"] == expected_panel
    assert json.loads(leaderboard_json.read_text(encoding="utf-8"))[
        "reality_panels"
    ] == expected_panel
    assert python_result["reality_panels"] == expected_panel
    assert "## Reality panel: reality-panel-v1" in score_report
    assert "## Reality panel: reality-panel-v1" in report_only

    forbidden = {
        Decimal(value) for value in residual_values
    } | {abs(Decimal(value)) for value in residual_values} | {
        Decimal(value) for value in predictions
    }
    number_pattern = re.compile(
        r"(?<![A-Za-z0-9_.])[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
    )
    for artifact in artifacts:
        rendered = artifact.read_text(encoding="utf-8")
        for token in number_pattern.findall(rendered):
            if Decimal(token) in forbidden:
                raise AssertionError(f"{artifact.name} disclosed a held-out value")
    for name, rendered in (
        ("score summary", scored_summary),
        ("score report", score_report),
        ("report-only summary", summary),
        ("report-only", report_only),
        ("measured headline", measured_summary),
        ("measured report", measured_report),
        ("panel sidecar", scored_sidecar),
        ("Python leaderboard", json.dumps(python_result)),
        ("Python leaderboard Markdown", python_markdown),
        ("leaderboard Markdown", leaderboard_markdown.read_text(encoding="utf-8")),
    ):
        for token in number_pattern.findall(rendered):
            if Decimal(token) in forbidden:
                raise AssertionError(f"{name} disclosed a held-out value")

    def score_no_panel(score_context, path, *, engines=None, **_kwargs):
        assert _kwargs.get("catalog") is score_context.observations
        path.parent.mkdir(parents=True, exist_ok=True)
        path.with_name(path.name + ".partial").write_text(
            json.dumps(stamp) + "\n", encoding="utf-8"
        )
        aggregate = score_module._ScorePayloadAccumulator(score_context, engines)
        aggregate.reality_panel = None
        return 0, SimpleNamespace(
            aggregate=aggregate,
            family_band_values={},
            headline_band_values={},
            tier_band_values={},
            engine_cache_counters={},
            engine_cache_runtime_identities={},
            shard_failures=(),
            static_refusals=(),
            selected_reference_count=0,
            selected_reference_ids=frozenset(),
        )

    monkeypatch.setattr(scorer_cli, "_score_store_to_jsonl", score_no_panel)
    assert scorer_cli.main(
        [
            "--root",
            str(root),
            "--engine-cache",
            str(engine_cache_path),
            "--engines",
            "internal-analytical",
            "--measured-headline",
        ]
    ) == 0
    filtered_measured_summary = json.loads(
        (battery / "score-summary.json").read_text(encoding="utf-8")
    )
    assert "reality_panels" not in filtered_measured_summary
    # This fixture has no held-out rows in the measured run's scope, so the
    # replacement ledger has no panel sidecar to read.
    assert not sidecar_path.exists()
    assert load_reality_panel_report(sidecar_path) is None


def _assert_pin_catalog_excludes_independent_pin_from_both_scorer_paths(
    tmp_path: Path,
    monkeypatch,
    capsys,
    fresh_default_panel_identity_resolver,
    *,
    source: str,
    registry_aliases: frozenset[str] | None = None,
) -> None:
    from simulator.battery import reality_panel

    hidden_key = "synthetic-independent-pin-key"
    hidden_alias = (
        f"{source}::SYNTHETIC_HELDOUT_PIN_SENTINEL::"
        "p_sat::vapour::internal-analytical"
    )
    hidden_short_key = source
    public_key = "synthetic-public-observation"
    if registry_aliases is not None:
        monkeypatch.setattr(
            reality_panel,
            "_independent_identity_registry",
            lambda *_args: registry_aliases,
        )
    hidden_centre = "901.25"
    hidden_band = "0.007"
    hidden_short_centre = "902.5"
    hidden_short_band = "0.10"
    stamp = {
        "kind": "battery_store_stamp",
        "residual_format": 2,
        "revision": "fixture",
        "rows_in": 0,
        "observations": 0,
        "works": 0,
        "experiments": 0,
        "queue": 0,
        "hard_issues": 0,
    }
    root = tmp_path / "pin-root"
    battery = root / "data" / "battery"
    battery.mkdir(parents=True)
    pins = {
        "never_widen": True,
        "key_map": {},
        "pin_band_records": [
            {
                "key": hidden_key,
                "aliases": [hidden_alias],
                "expected_outcome": "match",
                "evidence": "held-out test fixture",
                "centre": hidden_centre,
                "metric": {"operation": "dex", "unit": "dimensionless"},
                "pin_band": {"value": hidden_band, "unit": "dimensionless"},
            },
            {
                "key": hidden_short_key,
                "expected_outcome": "match",
                "evidence": "held-out short-key fixture",
                "centre": hidden_short_centre,
                "metric": {"operation": "dex", "unit": "dimensionless"},
                "pin_band": {
                    "value": hidden_short_band,
                    "unit": "dimensionless",
                },
            },
            {
                "key": public_key,
                "expected_outcome": "match",
                "evidence": "public test fixture",
                "centre": "0.125",
                "metric": {"operation": "dex", "unit": "dimensionless"},
                "pin_band": {"value": "0.05", "unit": "dimensionless"},
            },
        ],
    }
    (battery / "pins.yaml").write_text(json.dumps(pins), encoding="utf-8")
    public_work = F.work("public-source")
    public_experiment = F.tabulation_experiment(work_id=public_work.work_id)
    public_observation = F.observation(
        public_key,
        public_experiment.experiment_id,
        F.psat_identity("Na"),
        Decimal("0.125"),
        source_id="public-source",
    )
    context = ScoreContext(
        {public_work.work_id: public_work},
        {public_experiment.experiment_id: public_experiment},
        {public_key: public_observation},
        root=root,
    )
    monkeypatch.setattr(score_module, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(scorer_cli, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(scorer_cli, "load_score_context", lambda _root=None, *, sources=None: context)
    monkeypatch.setattr(scorer_cli, "load_residuals_stamp", lambda _path: stamp)
    monkeypatch.setattr(
        scorer_cli, "emit_store_stamp_mismatch_warning", lambda *_: None
    )
    monkeypatch.setattr(scorer_cli, "load_legacy_score_rows", lambda _root=None: ())
    monkeypatch.setattr(scorer_cli, "status_diff_rows", lambda **_kwargs: ([], []))
    monkeypatch.setattr(scorer_cli, "_attach_engine_cache_summary", lambda *_: None)
    monkeypatch.setattr(
        scorer_cli,
        "format_nasa9_fit_comparison_stratum",
        lambda report, _data: report,
    )
    monkeypatch.setattr(
        scorer_cli, "nasa9_fit_comparison_report_data", lambda rows: tuple(rows)
    )

    def empty_compilation_comparisons(_context, path, **_kwargs):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")

    monkeypatch.setattr(
        scorer_cli,
        "_write_compilation_comparisons_jsonl",
        empty_compilation_comparisons,
    )

    def empty_score(score_context, path, *, engines=None, **_kwargs):
        assert _kwargs.get("catalog") is score_context.observations
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".partial")
        partial.write_text(json.dumps(stamp) + "\n", encoding="utf-8")
        aggregate = score_module._ScorePayloadAccumulator(score_context, engines)
        return 0, SimpleNamespace(
            family_band_values={},
            headline_band_values={},
            tier_band_values={},
            aggregate=aggregate,
            engine_cache_counters={},
            engine_cache_runtime_identities={},
            shard_failures=(),
            static_refusals=(),
            selected_reference_count=0,
            selected_reference_ids=frozenset(),
        )

    monkeypatch.setattr(scorer_cli, "_score_store_to_jsonl", empty_score)
    engine_cache_path = root / "engine-cache.sqlite"
    assert scorer_cli.main(
        ["--root", str(root), "--engine-cache", str(engine_cache_path)]
    ) == 0
    normal_report = (battery / "score-report.md").read_text(encoding="utf-8")
    normal_console = capsys.readouterr()

    (battery / "residuals.jsonl").write_text(
        json.dumps(stamp) + "\n", encoding="utf-8"
    )
    assert scorer_cli.main(
        [
            "--root",
            str(root),
            "--engine-cache",
            str(engine_cache_path),
            "--report-only",
        ]
    ) == 0
    report_only = (battery / "score-report.md").read_text(encoding="utf-8")
    report_only_console = capsys.readouterr()

    for report, console in (
        (normal_report, normal_console),
        (report_only, report_only_console),
    ):
        output = report + console.out + console.err
        assert public_key in report
        assert "no_live_residual_for_reference" in report
        for sentinel in (
            hidden_key,
            hidden_alias,
            hidden_centre,
            hidden_band,
            hidden_short_key,
            hidden_short_centre,
            hidden_short_band,
        ):
            assert sentinel not in output


def test_real_pin_catalog_excludes_held_out_pin_from_both_scorer_paths(
    tmp_path: Path, monkeypatch, capsys, fresh_default_panel_identity_resolver
) -> None:
    from simulator.battery.reality_panel import _independent_identity_registry

    source = _REAL_PANEL_SOURCE
    assert source in _independent_identity_registry()
    _assert_pin_catalog_excludes_independent_pin_from_both_scorer_paths(
        tmp_path,
        monkeypatch,
        capsys,
        fresh_default_panel_identity_resolver,
        source=source,
    )


def test_real_store_loader_withholds_held_out_pin_from_both_scorer_paths(
    tmp_path: Path, monkeypatch, capsys, fresh_default_panel_identity_resolver
) -> None:
    from simulator.battery import migrate
    from simulator.battery.reality_panel import _independent_identity_registry

    source = _REAL_PANEL_SOURCE
    assert source in _independent_identity_registry()
    root = tmp_path / "real-score-context-root"
    work = F.work("synthetic-real-loader-heldout-work")
    experiment = F.tabulation_experiment(
        "synthetic-real-loader-heldout-work::experiment::one", work.work_id
    )
    observation_id = "synthetic-real-loader-observation"
    observation = F.observation(
        observation_id,
        experiment.experiment_id,
        F.psat_identity("Na"),
        Decimal("1"),
        source_id=source,
    )
    migration_result = migrate.MigrationResult(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations={observation_id: observation},
        experiments_by_work={work.work_id: [experiment.experiment_id]},
        observations_by_source={source: [observation_id]},
    )
    migrate.write_outputs(migration_result, root)
    battery = root / "data" / "battery"
    sentinel = "R27_REAL_STORE_LOADER_PIN_SENTINEL"
    (battery / "pins.yaml").write_text(
        json.dumps(
            {
                "never_widen": True,
                "key_map": {},
                "pin_band_records": [
                    {
                        "key": source,
                        "expected_outcome": "match",
                        "evidence": sentinel,
                        "centre": "0.25",
                        "metric": {"operation": "dex", "unit": "dimensionless"},
                        "pin_band": {"value": "0.05", "unit": "dimensionless"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    loaded_context = scorer_cli.load_score_context(root)
    assert any(
        item.source_id == source
        for item in loaded_context.observations.values()
    )
    stamp = {
        "kind": "battery_store_stamp",
        "residual_format": 2,
        "revision": "synthetic-real-loader-fixture",
        "rows_in": 1,
        "observations": 1,
        "works": 1,
        "experiments": 1,
        "queue": 0,
        "hard_issues": 0,
    }
    monkeypatch.setattr(score_module, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(scorer_cli, "derive_store_stamp", lambda _root=None: stamp)
    monkeypatch.setattr(scorer_cli, "load_residuals_stamp", lambda _path: stamp)
    monkeypatch.setattr(
        scorer_cli, "load_legacy_score_rows", lambda _root=None: ()
    )
    monkeypatch.setattr(scorer_cli, "status_diff_rows", lambda **_kwargs: ([], []))
    monkeypatch.setattr(
        scorer_cli, "_attach_engine_cache_summary", lambda *_args: None
    )

    def empty_comparisons(_context, path, **_kwargs):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")

    monkeypatch.setattr(
        scorer_cli, "_write_compilation_comparisons_jsonl", empty_comparisons
    )

    def empty_score(score_context, path, *, engines=None, **_kwargs):
        assert any(
            item.source_id == source
            for item in score_context.observations.values()
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.with_name(path.name + ".partial").write_text(
            json.dumps(stamp) + "\n", encoding="utf-8"
        )
        aggregate = score_module._ScorePayloadAccumulator(score_context, engines)
        return 0, SimpleNamespace(
            family_band_values={},
            headline_band_values={},
            tier_band_values={},
            aggregate=aggregate,
            engine_cache_counters={},
            engine_cache_runtime_identities={},
            shard_failures=(),
            static_refusals=(),
            selected_reference_count=0,
            selected_reference_ids=frozenset(),
        )

    monkeypatch.setattr(scorer_cli, "_score_store_to_jsonl", empty_score)
    engine_cache_path = root / "engine-cache.sqlite"
    assert scorer_cli.main(
        ["--root", str(root), "--engine-cache", str(engine_cache_path)]
    ) == 0
    normal_report = (battery / "score-report.md").read_text(encoding="utf-8")
    normal_output = capsys.readouterr()

    (battery / "residuals.jsonl").write_text(
        json.dumps(stamp) + "\n", encoding="utf-8"
    )
    assert scorer_cli.main(
        [
            "--root",
            str(root),
            "--engine-cache",
            str(engine_cache_path),
            "--report-only",
        ]
    ) == 0
    report_only = (battery / "score-report.md").read_text(encoding="utf-8")
    report_only_output = capsys.readouterr()
    for report, output in (
        (normal_report, normal_output),
        (report_only, report_only_output),
    ):
        assert "held_out_panel_pin" in report
        assert sentinel not in report + output.out + output.err


def test_synthetic_pin_catalog_excludes_independent_pin_from_both_scorer_paths(
    tmp_path: Path, monkeypatch, capsys, fresh_default_panel_identity_resolver
) -> None:
    source = "synthetic-independent-source"
    _assert_pin_catalog_excludes_independent_pin_from_both_scorer_paths(
        tmp_path,
        monkeypatch,
        capsys,
        fresh_default_panel_identity_resolver,
        source=source,
        registry_aliases=frozenset(
            {
                source,
                "synthetic-independent-pin-key",
                f"{source}::SYNTHETIC_HELDOUT_PIN_SENTINEL::"
                "p_sat::vapour::internal-analytical",
            }
        ),
    )


def test_held_out_compilation_pin_is_filtered_in_all_pin_checker_entries(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from scripts import check_compilation_pin_sidecar as checker

    source = "synthetic-independent-source"
    reference = f"{source}::synthetic-record"
    observations = _use_synthetic_independent_source(
        monkeypatch, source, observation_id=reference
    )
    identity_index = _observation_source_index(observations)
    monkeypatch.setattr(
        checker,
        "_load_reality_panel_observation_index",
        lambda _root, _sources=None: (observations, identity_index),
    )
    pin_key = reference
    centre = "123.456"
    band = "0.271"
    live = "123.9"
    record = PinBandRecord(
        key=pin_key,
        expected_outcome="match",
        evidence="synthetic held-out pin test",
        centre=Decimal(centre),
        metric_operation=MetricOperation.ABSOLUTE.value,
        metric_unit="synthetic-unit",
        pin_band_value=Decimal(band),
        pin_band_unit="synthetic-unit",
    )
    comparison = {
        "reference_id": reference,
        "quantity": "delta_fG",
        "comparison_channel": "nasa_cea_9",
        "comparison_key": pin_key,
        "status": "match",
        "value": live,
        "band": band,
    }
    comparisons: list[dict[str, str]] = []
    failures = pin_failures(
        [],
        [record],
        compilation_comparisons=[comparison],
        observations=observations,
        comparisons=comparisons,
    )
    direct_output = json.dumps({"failures": failures, "comparisons": comparisons})
    assert failures == [
        {"reason": "held_out_panel_pin", "unattributed_unmatched_count": 1}
    ]
    assert comparisons == []
    for sentinel in (pin_key, centre, band, live):
        assert sentinel not in direct_output

    residuals = tmp_path / "residuals.jsonl"
    residuals.write_text('{"kind":"battery_store_stamp","residual_format":2}\n', encoding="utf-8")
    sidecar = tmp_path / "compilation-comparisons.jsonl"
    sidecar.write_text(json.dumps(comparison) + "\n", encoding="utf-8")
    pins_path = tmp_path / "pins.json"
    pins_path.write_text(
        json.dumps({"pin_band_records": [pin_to_plain(record)]}), encoding="utf-8"
    )
    assert checker.main(
        ["--residuals", str(residuals), "--sidecar", str(sidecar), "--pins", str(pins_path)]
    ) == 0
    script_output = capsys.readouterr().out
    assert "pins_total=1" in script_output
    assert "held_out=1" in script_output
    assert '"held_out_panel_pin": 1' in script_output
    assert "unmatched=0" in script_output
    for sentinel in (pin_key, centre, band, live):
        assert sentinel not in script_output



def test_most_restrictive_pin_identity_hides_heldout_key_everywhere(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from scripts import check_compilation_pin_sidecar as checker

    from simulator.battery import reality_panel

    public_observation_id = "synthetic-public-pin-alias-observation"
    public_observation = F.observation(
        public_observation_id,
        "synthetic-public-pin-alias-work::experiment::one",
        F.o2_identity(),
        Decimal("0"),
        source_id="synthetic-public-pin-alias-source",
    )
    observations = {public_observation_id: public_observation}
    identity_index = _observation_source_index(observations)
    monkeypatch.setattr(
        checker,
        "_load_reality_panel_observation_index",
        lambda _root, _sources=None: (observations, identity_index),
    )
    public_alias = (
        f"{public_observation_id}::delta_fG::thermochemistry::internal-analytical"
    )
    heldout_key = (
        f"janaf::{_REAL_PANEL_RECORD_ID}:T=1800::"
        "nasa_cea_9::delta_fG_kJ_mol"
    )
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda *_args: frozenset({heldout_key, _REAL_PANEL_RECORD_ID}),
    )
    pin = PinBandRecord(
        key=heldout_key,
        aliases=(public_alias,),
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="held-out identity conflict fixture",
        centre=Decimal("12345.678"),
        pin_band_value=Decimal("0.012345"),
    )

    residuals = tmp_path / "residuals.jsonl"
    residuals.write_text('{"kind":"battery_store_stamp","residual_format":2}\n', encoding="utf-8")
    sidecar = tmp_path / "compilation-comparisons.jsonl"
    sidecar.write_text("", encoding="utf-8")
    pins_path = tmp_path / "pins.yaml"
    pins_path.write_text(
        json.dumps({"pin_band_records": [pin_to_plain(pin)]}),
        encoding="utf-8",
    )
    resolvers = []
    build_resolver = checker._build_identity_resolver

    def capture_resolver(
        observations,
        *,
        comparison_rows=None,
        identity_index=None,
        registry_check=True,
    ):
        resolver = build_resolver(
            observations,
            comparison_rows=comparison_rows,
            identity_index=identity_index,
            registry_check=registry_check,
        )
        resolvers.append(resolver)
        return resolver

    monkeypatch.setattr(checker, "_build_identity_resolver", capture_resolver)
    assert checker.main(
        [
            "--residuals",
            str(residuals),
            "--sidecar",
            str(sidecar),
            "--pins",
            str(pins_path),
        ]
    ) == 0
    assert len(resolvers) == 1
    resolver = resolvers[0]
    observations = resolver.observations
    assert resolver.source_ids({"reference": public_alias}) == (
        public_observation.source_id,
    )
    assert resolver.source_class(pin) == "held-out"
    direct_failures = pin_failures(
        (), (pin,), observations=observations, resolver=resolver
    )
    assert direct_failures == [
        {
            "reason": "held_out_panel_pin",
            "unattributed_unmatched_count": 1,
        }
    ]
    report = render_score_report_from_payloads(
        (),
        engines=(Engine.INTERNAL_ANALYTICAL,),
        hostname="held-out-identity-conflict",
        pin_failures=direct_failures,
        observations=observations,
        output_directory=tmp_path,
    )
    assert "held_out_panel_pin: 1 unattributed" in report
    for sentinel in (heldout_key, str(pin.centre), str(pin.pin_band_value)):
        assert sentinel not in json.dumps(direct_failures)
        assert sentinel not in report

    checker_output = capsys.readouterr().out
    assert "pins_total=1" in checker_output
    assert "held_out=1" in checker_output
    assert '"held_out_panel_pin": 1' in checker_output
    for sentinel in (heldout_key, str(pin.centre), str(pin.pin_band_value)):
        assert sentinel not in checker_output


def test_reality_panel_sentinel_is_absent_from_every_report_path(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    source = "synthetic-independent-source"
    observation_id = f"{source}::synthetic-observation"
    _use_synthetic_independent_source(
        monkeypatch, source, observation_id=observation_id
    )
    sentinel_key = (
        f"{observation_id}::delta_fG::vapour::"
        "internal-analytical"
    )
    live_sentinel = "987654.321"
    pin_sentinel = "PIN_SENTINEL_OUTSIDE_BAND"
    invalid_sentinels = ("INVALID_HELDOUT_A", "INVALID_HELDOUT_B")
    store_stamp = {
        "kind": "battery_store_stamp",
        "residual_format": 2,
        "revision": "fixture",
        "rows_in": 2,
        "observations": 2,
        "works": 1,
        "experiments": 1,
        "queue": 0,
        "hard_issues": 0,
    }

    def payload_rows() -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        held_out = _row(source, sentinel_key, value="0.7134251")
        held_out["key"] = sentinel_key
        held_out["score_eligible"] = True
        held_out["pin_outcome"] = pin_sentinel
        held_out["candidate_observation"]["value"]["point"] = live_sentinel
        held_out["numeric"]["decision_band"] = {
            "unit": "dimensionless",
            "value": "0.3",
        }
        invalid_rows = []
        for index, value in enumerate(invalid_sentinels, start=1):
            row = _row(
                source,
                f"{source}::invalid-heldout-{index}",
                value=value,
            )
            row["key"] = f"{source}::invalid-heldout-{index}"
            row["score_eligible"] = True
            row["numeric"]["decision_band"] = {
                "unit": "dimensionless",
                "value": "0.3",
            }
            invalid_rows.append(row)
        public = [
            _row("public-source", "public-observation-a", value="0.1"),
            _row("public-source", "public-observation-b", value="0.2"),
        ]
        return [held_out, *invalid_rows, *public], public

    full_rows, public_rows = payload_rows()
    work = F.work(source)
    experiment = F.tabulation_experiment(work_id=work.work_id)
    observation = F.observation(
        observation_id,
        experiment.experiment_id,
        F.psat_identity("Na", T_K=Decimal("1800")),
        Decimal(live_sentinel),
        source_id=source,
    )
    context = ScoreContext(
        {work.work_id: work},
        {experiment.experiment_id: experiment},
        {observation_id: observation},
        hostname="sentinel-test",
        root=tmp_path,
    )
    heldout_pin = PinBandRecord(
        key=sentinel_key,
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="held-out sentinel fixture",
        centre=Decimal("812345.678901"),
        pin_band_value=Decimal("0.123456789"),
    )
    monkeypatch.setattr(score_module, "derive_store_stamp", lambda _root=None: store_stamp)
    monkeypatch.setattr(scorer_cli, "derive_store_stamp", lambda _root=None: store_stamp)
    monkeypatch.setattr(scorer_cli, "load_score_context", lambda _root=None, *, sources=None: context)
    monkeypatch.setattr(scorer_cli, "load_residuals_stamp", lambda _path: store_stamp)
    monkeypatch.setattr(scorer_cli, "emit_store_stamp_mismatch_warning", lambda *_: None)
    monkeypatch.setattr(scorer_cli, "load_pins", lambda _path=None: {
        "key_map": {},
        "pin_band_records": [heldout_pin],
    })
    monkeypatch.setattr(scorer_cli, "_attach_engine_cache_summary", lambda *_: None)
    monkeypatch.setattr(scorer_cli, "format_nasa9_fit_comparison_stratum", lambda report, _data: report)
    monkeypatch.setattr(scorer_cli, "nasa9_fit_comparison_report_data", lambda rows: tuple(rows))

    def status_diffs(*, old_rows, new_rows, key_map):
        all_rows = (*tuple(old_rows), *tuple(new_rows))
        if any(row.get("key") == sentinel_key for row in all_rows):
            return ([{"key": sentinel_key, "status": "STATUS_SENTINEL"}], [])
        return ([], [])

    monkeypatch.setattr(scorer_cli, "status_diff_rows", status_diffs)
    monkeypatch.setattr(
        scorer_cli,
        "load_legacy_score_rows",
        lambda root=None: ([{"key": sentinel_key}] if root.name == "report-full" else []),
    )

    report_outputs = []
    summary_outputs = []
    report_stdout = []
    for name, rows in (("report-full", full_rows), ("report-public", public_rows)):
        root = tmp_path / name
        battery = root / "data" / "battery"
        battery.mkdir(parents=True)
        (battery / "pins.yaml").write_text("fixture: true\n", encoding="utf-8")
        (battery / "residuals.jsonl").write_text(
            json.dumps(store_stamp) + "\n" + "".join(
                json.dumps(row, sort_keys=True) + "\n" for row in rows
            ),
            encoding="utf-8",
        )
        comparison_rows = (
            [{
                "reference_id": sentinel_key,
                "comparison_channel": "nasa9_fit:internal-analytical",
                "value": "0.7134251",
            }]
            if name == "report-full"
            else []
        )
        (battery / "compilation-comparisons.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in comparison_rows),
            encoding="utf-8",
        )
        assert scorer_cli.main(
            ["--root", str(root), "--report-only", "--engines", "internal-analytical"]
        ) == 0
        report_outputs.append((battery / "score-report.md").read_text(encoding="utf-8"))
        summary_outputs.append((battery / "score-summary.json").read_text(encoding="utf-8"))
        report_stdout.append(capsys.readouterr().out)

    assert _panel_free_markdown(report_outputs[0]) == _panel_free_markdown(
        report_outputs[1]
    )
    assert _panel_free_json(summary_outputs[0]) == _panel_free_json(summary_outputs[1])
    assert report_stdout[0] == report_stdout[1]
    assert "Panel omitted: partial_run." in report_outputs[0]
    assert json.loads(summary_outputs[0])["reality_panels"] == {
        "panel_id": "reality-panel-v1",
        "omitted": "partial_run",
    }

    typed_holdout = replace(
        F.residual(
            key=sentinel_key,
            reference=observation_id,
            status=ResidualStatus.MATCH,
            rail=Rail.VAPOUR,
            score_eligible=True,
            numeric=ResidualNumeric(
                MetricOperation.DEX,
                "dimensionless",
                Decimal("0.7134251"),
                DecisionBand(Decimal("0.3"), "dimensionless", "fixture", "row_printed"),
            ),
        ),
        candidate=live_sentinel,
    )
    typed_public = F.residual(
        key="public-source::typed-public",
        reference="public-source::typed-public",
        status=ResidualStatus.MATCH,
        rail=Rail.VAPOUR,
        score_eligible=True,
        numeric=ResidualNumeric(
            MetricOperation.DEX,
            "dimensionless",
            Decimal("0.1"),
            DecisionBand(Decimal("0.3"), "dimensionless", "fixture", "row_printed"),
        ),
    )
    typed_all = (typed_holdout, typed_public)
    pin_diagnostic = tuple(
        pin_failures(
            [],
            (heldout_pin,),
            observations=context.observations,
            catalog=context.observations,
        )
    )
    status_diagnostic = ({"old_key": sentinel_key, "new_status": "STATUS_SENTINEL"},)

    typed_summaries = []
    typed_ledgers = []
    for name, residuals in (("typed-full", typed_all), ("typed-public", (typed_public,))):
        summary_path = tmp_path / f"{name}-summary.json"
        ledger_path = tmp_path / f"{name}-residuals.jsonl"
        write_headline_summary_json(
            residuals,
            summary_path,
            context=context,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            root=tmp_path,
            catalog=context.observations,
        )
        write_residuals_jsonl(
            residuals,
            context.observations,
            ledger_path,
            root=score_module.REPO_ROOT,
            catalog=context.observations,
        )
        typed_summaries.append(summary_path.read_text(encoding="utf-8"))
        typed_ledgers.append(ledger_path.read_text(encoding="utf-8"))
    assert _panel_free_json(typed_summaries[0]) == _panel_free_json(typed_summaries[1])
    _assert_ledgers_hide_the_same_rows(typed_ledgers[0], typed_ledgers[1])
    assert json.loads(typed_summaries[0])["reality_panels"] == {
        "panel_id": "reality-panel-v1",
        "omitted": "partial_run",
    }

    report_variants = (
        render_score_report_from_payloads(
            full_rows,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            hostname="sentinel-test",
            store_stamp=store_stamp,
            pin_failures=pin_diagnostic,
            status_diff=status_diagnostic,
            unmapped_legacy_keys=(sentinel_key,),
            observations=context.observations,
            catalog=context.observations,
            output_directory=tmp_path / "data" / "battery",
        ),
        _render_score_report_from_payloads_legacy(
            full_rows,
            context=context,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            pin_failures=pin_diagnostic,
            status_diff=status_diagnostic,
            unmapped_legacy_keys=(sentinel_key,),
            store_stamp=store_stamp,
            catalog=context.observations,
        ),
        render_score_report(
            typed_all,
            context=context,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            pin_failures=pin_diagnostic,
            status_diff=status_diagnostic,
            unmapped_legacy_keys=(sentinel_key,),
            root=tmp_path,
            catalog=context.observations,
        ),
    )
    public_report_variants = (
        render_score_report_from_payloads(
            public_rows,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            hostname="sentinel-test",
            store_stamp=store_stamp,
            observations=context.observations,
            catalog=context.observations,
            output_directory=tmp_path / "data" / "battery",
        ),
        _render_score_report_from_payloads_legacy(
            public_rows,
            context=context,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            store_stamp=store_stamp,
            catalog=context.observations,
        ),
        render_score_report(
            (typed_public,),
            context=context,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            root=tmp_path,
            catalog=context.observations,
        ),
    )
    for report_index, (full_report, public_report) in enumerate(
        zip(report_variants, public_report_variants)
    ):
        assert "held_out_panel_pin: 1 unattributed" in full_report
        assert "held_out_panel_pin: 1 unattributed" not in public_report
        pin_heading = full_report.find("## Pin failures")
        assert pin_heading >= 0
        next_heading = full_report.find("\n## ", pin_heading + 1)
        assert next_heading >= 0
        pin_section = full_report[pin_heading:next_heading]
        assert pin_section.count("held_out_panel_pin: 1 unattributed") == 1
        assert "1 pin failures (coverage or outside pin_band)." in pin_section
        public_pin_heading = public_report.find("## Pin failures")
        public_pin_end = public_report.find("\n## ", public_pin_heading + 1)
        assert public_pin_heading >= 0 and public_pin_end >= 0
        public_pin_section = public_report[public_pin_heading:public_pin_end]
        assert "held_out_panel_pin: 1 unattributed" not in public_pin_section
        assert not any(
            line.partition(" pin failures ")[0].isdigit()
            for line in public_pin_section.splitlines()
        )
        for sentinel in (
            sentinel_key,
            live_sentinel,
            pin_sentinel,
            *invalid_sentinels,
            str(heldout_pin.centre),
            str(heldout_pin.pin_band_value),
            "STATUS_SENTINEL",
        ):
            assert sentinel not in full_report
        def without_pin_section(report: str) -> str:
            rendered = _panel_free_markdown(report)
            start = rendered.find("## Pin failures")
            if start < 0:
                return rendered
            end = rendered.find("\n## ", start + 1)
            if end < 0:
                return rendered[:start]
            return rendered[:start] + rendered[end + 1 :]

        full_without_allowed_pin_count = without_pin_section(full_report)
        public_without_allowed_pin_count = without_pin_section(public_report)
        assert full_without_allowed_pin_count == public_without_allowed_pin_count, (
            f"report renderer {report_index} changed beyond allowed aggregate counts"
        )
    stream_rows = full_rows
    compact_refusal = F.residual(
        key=sentinel_key,
        reference=sentinel_key,
        status=ResidualStatus.REFUSED,
        rail=Rail.VAPOUR,
        execution=ExecutionState.UNSUPPORTED,
        quantity=Quantity.P_SAT,
        refusal=ResidualRefusal(
            RefusalReason.UNSUPPORTED,
            {"reason": "quantity_not_predicted", "quantity": "p_sat"},
        ),
    )
    stream_refusal = compact_refusal

    def fake_score(context, *, _stream=None, engines=None, **_kwargs):
        for row in stream_rows:
            _stream.append_payload_line(json.dumps(row).encode("utf-8"))
        if stream_refusal is not None:
            _stream.append(stream_refusal, None)
        _stream.finalize(context=context, engines=engines)

    monkeypatch.setattr(score_module, "_score_store_with_decisions", fake_score)
    monkeypatch.setattr(engine_cache, "_engine_cache_path_scope_state", lambda: None)
    monkeypatch.setattr(engine_cache, "engine_cache_counters", lambda reset=False: {})
    monkeypatch.setattr(engine_cache, "engine_cache_runtime_identities", lambda *, reset=False: {})
    streamed_ledgers = []
    streamed_summaries = []
    streamed_aggregates = []
    for name, rows in (("stream-full", full_rows), ("stream-public", public_rows)):
        stream_rows = rows
        stream_refusal = compact_refusal if name == "stream-full" else None
        ledger_path = tmp_path / f"{name}.jsonl"
        count, metadata = _score_store_to_jsonl(
            context,
            ledger_path,
            root=tmp_path,
            engines=SCORE_ENGINE_SET,
            workers=1,
            compact_static_refusals=True,
        )
        assert count == len(public_rows)
        summary_path = tmp_path / f"{name}-summary.json"
        _write_headline_summary_from_accumulator_json(
            metadata.aggregate, summary_path, store_stamp=store_stamp
        )
        streamed_ledgers.append(
            ledger_path.with_name(ledger_path.name + ".partial").read_text(
                encoding="utf-8"
            )
        )
        streamed_summaries.append(summary_path.read_text(encoding="utf-8"))
        streamed_aggregates.append(metadata.aggregate.reality_panel)
    _assert_ledgers_hide_the_same_rows(streamed_ledgers[0], streamed_ledgers[1])
    assert _panel_free_json(streamed_summaries[0]) == _panel_free_json(
        streamed_summaries[1]
    )
    assert any(
        row.get("suppressed") == "n<3"
        for row in json.loads(streamed_summaries[0])["reality_panels"]["headline_rows"]
    )
    assert streamed_aggregates[0]["classes"]["independent"]["refusal_counts"] == {
        "unsupported:quantity_not_predicted": 1
    }

    full_archive = tmp_path / "full.tgz"
    public_archive = tmp_path / "public.tgz"
    _write_archive(full_archive, full_rows)
    _write_archive(public_archive, public_rows)
    full_result = leaderboard(full_rows, feedstock="all", level="row", limit=10)
    public_result = leaderboard(public_rows, feedstock="all", level="row", limit=10)
    assert full_result["reality_panels"] == {
        "panel_id": "reality-panel-v1",
        "omitted": "partial_run",
    }
    assert _panel_free_json(_json_text(full_result)) == _panel_free_json(
        _json_text(public_result)
    )
    full_markdown = _markdown(full_result, reality_panel=full_result["reality_panels"])
    public_markdown = _markdown(public_result)
    assert _panel_free_markdown(full_markdown) == _panel_free_markdown(
        public_markdown
    )
    assert _csv_text(full_result) == _csv_text(public_result)

    leaderboard_outputs = [full_result, _json_text(full_result), full_markdown, _csv_text(full_result)]
    json_stdout = []
    csv_stdout = []
    markdown_stdout = []
    for archive, json_capture, csv_capture, md_capture in (
        (full_archive, json_stdout, csv_stdout, markdown_stdout),
        (public_archive, json_stdout, csv_stdout, markdown_stdout),
    ):
        assert main(["--archive", str(archive), "--feedstock", "all", "--format", "json"]) == 0
        json_capture.append(capsys.readouterr().out)
        assert main(["--archive", str(archive), "--feedstock", "all", "--format", "csv"]) == 0
        csv_capture.append(capsys.readouterr().out)
        assert main(["--archive", str(archive), "--feedstock", "all", "--format", "md"]) == 0
        md_capture.append(capsys.readouterr().out)
    assert _panel_free_json(json_stdout[0]) == _panel_free_json(json_stdout[1])
    assert csv_stdout[0] == csv_stdout[1]
    assert _panel_free_markdown(markdown_stdout[0]) == _panel_free_markdown(
        markdown_stdout[1]
    )

    full_out = tmp_path / "full-leaderboard.csv"
    public_out = tmp_path / "public-leaderboard.csv"
    public_sidecar = public_out.with_name("public-leaderboard-reality-panels.csv")
    public_sidecar.write_text("stale SENTINELHELDOUT\n", encoding="utf-8")
    assert main([
        "--archive", str(full_archive), "--feedstock", "all", "--format", "csv",
        "--out", str(full_out),
    ]) == 0
    full_sidecar = full_out.with_name("full-leaderboard-reality-panels.csv")
    assert not full_sidecar.exists()
    assert main([
        "--archive", str(public_archive), "--feedstock", "all", "--format", "csv",
        "--out", str(public_out),
    ]) == 0
    assert not public_sidecar.exists()
    assert full_out.read_text(encoding="utf-8") == public_out.read_text(encoding="utf-8")

    outputs: list[object] = [
        *report_outputs,
        *summary_outputs,
        *report_stdout,
        *typed_summaries,
        *typed_ledgers,
        *report_variants,
        *public_report_variants,
        *streamed_ledgers,
        *streamed_summaries,
        *streamed_aggregates,
        *leaderboard_outputs,
        *json_stdout,
        *csv_stdout,
        *markdown_stdout,
        full_out.read_text(encoding="utf-8"),
        public_out.read_text(encoding="utf-8"),
    ]
    sentinels = (
        "0.7134251",
        live_sentinel,
        "SENTINELHELDOUT",
        pin_sentinel,
        "STATUS_SENTINEL",
        *invalid_sentinels,
    )
    for output in outputs:
        rendered = output if isinstance(output, str) else json.dumps(output, default=str, sort_keys=True)
        for sentinel in sentinels:
            assert sentinel not in rendered


def test_archive_resolver_reloads_catalog_and_registry_after_store_replacement(
    tmp_path: Path,
    monkeypatch,
    fresh_default_panel_identity_resolver,
) -> None:
    from simulator.battery import compilation_tier, migrate, reality_panel

    root = tmp_path / "repository"
    store_input = root / "synthetic-observation-store.yaml"
    store_input.parent.mkdir(parents=True)
    store_input.write_text("original", encoding="utf-8")
    alias_path = root / "data" / "literature" / "works" / "ALIASES.yaml"
    alias_path.parent.mkdir(parents=True)
    alias_path.write_text("disabled", encoding="utf-8")
    independent_source = "synthetic-independent-source"
    public_source = "synthetic-public-source"
    registry_anchor = "synthetic-independent-registry-anchor"
    work_id = "synthetic-independent-work"
    row_alias = "synthetic-registry-only-alias"
    added_catalog_identity = "synthetic-new-public-catalog-identity"
    calls = 0
    resolvers = []

    def observation(source_id: str, identity: str) -> SimpleNamespace:
        work_reference = work_id if source_id == independent_source else source_id
        return SimpleNamespace(
            source_id=source_id,
            observation_id=identity,
            experiment_id=f"{work_reference}::experiment::synthetic",
            locator=None,
            provenance=None,
        )

    def load_observations(_root, tokens):
        nonlocal calls
        calls += 1
        catalog = {
            registry_anchor: observation(
                independent_source,
                registry_anchor,
            ),
        }
        if store_input.read_text(encoding="utf-8") == "replacement":
            catalog[added_catalog_identity] = observation(
                public_source, added_catalog_identity
            )
        if tokens is None:
            return catalog
        return {
            identity: item
            for identity, item in catalog.items()
            if any(token in item.source_id.casefold() for token in tokens)
        }

    monkeypatch.setattr(leaderboard_module, "ROOT", root)
    monkeypatch.setattr(
        leaderboard_module,
        "load_config_bundle",
        lambda _root=None, **_kwargs: SimpleNamespace(feedstocks={}),
    )
    monkeypatch.setattr(migrate, "REPO_ROOT", root)
    monkeypatch.setattr(migrate, "ALIASES_PATH", alias_path)
    monkeypatch.setattr(migrate, "iter_observation_store_paths", lambda _path, _pattern="*.yaml": [store_input])

    def load_aliases(_path=None):
        if alias_path.read_text(encoding="utf-8") == "enabled":
            return {row_alias: work_id}
        return {}

    monkeypatch.setattr(migrate, "load_aliases", load_aliases)
    monkeypatch.setattr(migrate, "_load_migrated_observations", load_observations)
    monkeypatch.setattr(
        compilation_tier, "_load_battery_compilation_comparisons", lambda _root: ()
    )
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                independent_source, "independent", "synthetic fixture"
            ),
        ),
    )

    original_resolver = leaderboard_module._default_panel_identity_resolver

    def capture_resolver(**kwargs):
        resolver = original_resolver(**kwargs)
        resolvers.append(resolver)
        return resolver

    monkeypatch.setattr(
        leaderboard_module, "_default_panel_identity_resolver", capture_resolver
    )
    row = {
        "reference": row_alias,
        "status": "refused",
        "rail": "synthetic-rail",
        "candidate_request": {"engine": "synthetic-engine"},
        "refusal": {"reason": "synthetic-refusal"},
    }
    ledger = tmp_path / "archive-residuals.jsonl"
    ledger.write_text(
        json.dumps({"kind": "battery_store_stamp", "residual_format": 2, "revision": "fixture"})
        + "\n"
        + json.dumps(row)
        + "\n",
        encoding="utf-8",
    )
    comparisons = tmp_path / "compilation-comparisons.jsonl"
    comparisons.write_text("", encoding="utf-8")
    archive = tmp_path / "archive.tgz"
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(ledger, arcname="data/battery/residuals.jsonl")
        bundle.add(
            comparisons,
            arcname="data/battery/compilation-comparisons.jsonl",
        )

    def report() -> dict[str, object]:
        output = tmp_path / "leaderboard.json"
        assert main(
            [
                "--archive",
                str(archive),
                "--feedstock",
                "all",
                "--format",
                "json",
                "--out",
                str(output),
            ]
        ) == 0
        return json.loads(output.read_text(encoding="utf-8"))

    first = report()
    assert first["filters"]["refused_count"] == 1
    store_input.write_text("replacement", encoding="utf-8")
    second = report()
    assert second["filters"]["refused_count"] == 1
    assert added_catalog_identity in resolvers[-1].observations
    alias_path.write_text("enabled", encoding="utf-8")
    third = report()
    assert third["filters"]["refused_count"] == 0
    assert row_alias in resolvers[-1].independent_identities
    assert calls == 6


def test_default_panel_resolver_reuses_the_comparison_bundle(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import compilation_tier, migrate, pins, reality_panel

    source_id = "synthetic-independent-source"
    observation_id = f"{source_id}::synthetic-record::T=1900"
    comparison_key = "synthetic-sidecar-alias-first"
    observation = SimpleNamespace(
        source_id=source_id,
        observation_id=observation_id,
        experiment_id="synthetic-work::experiment::one",
        locator=None,
        provenance=None,
    )
    calls = {
        "observation_loads": 0,
        "identity_index_builds": 0,
        "registry_builds": 0,
        "comparison_passes": 0,
        "resolvers": 0,
        "pin_catalog_loads": 0,
    }
    requested_source_sets = []
    sidecar = tmp_path / "data" / "battery" / "compilation-comparisons.jsonl"
    sidecar.parent.mkdir(parents=True)
    sidecar.write_text(
        json.dumps(
            {"reference_id": observation_id, "comparison_key": comparison_key}
        )
        + "\n",
        encoding="utf-8",
    )
    cached_resolver = leaderboard_module._cached_default_panel_identity_resolver
    registry_builder = reality_panel._independent_identity_registry
    cached_index = reality_panel._load_reality_panel_observation_index
    cached_resolver.cache_clear()
    registry_builder.cache_clear()
    cached_index.cache_clear()
    monkeypatch.setattr(leaderboard_module, "ROOT", tmp_path)
    monkeypatch.setattr(
        leaderboard_module,
        "load_config_bundle",
        lambda _root=None, **_kwargs: SimpleNamespace(feedstocks={}),
    )
    monkeypatch.setattr(migrate, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(migrate, "load_aliases", lambda _path=None: {})
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                source_id, "independent", "synthetic fixture"
            ),
        ),
    )

    def load_observations(_root, tokens):
        calls["observation_loads"] += 1
        requested_source_sets.append(tokens)
        return {observation_id: observation}

    monkeypatch.setattr(migrate, "_load_migrated_observations", load_observations)
    monkeypatch.setattr(
        migrate,
        "load_migrated_store",
        lambda *_args, **_kwargs: pytest.fail("identity lookup loaded work records"),
    )
    build_source_index = reality_panel._observation_source_index

    def counted_source_index(*args, **kwargs):
        calls["identity_index_builds"] += 1
        return build_source_index(*args, **kwargs)

    monkeypatch.setattr(
        reality_panel, "_observation_source_index", counted_source_index
    )

    parse_comparisons = compilation_tier._iter_compilation_comparisons_jsonl

    def count_comparison_pass(lines):
        calls["comparison_passes"] += 1
        yield from parse_comparisons(lines)

    monkeypatch.setattr(
        compilation_tier, "_iter_compilation_comparisons_jsonl", count_comparison_pass
    )
    load_pin_catalog = pins.load_pins

    def counted_pin_catalog(*args, **kwargs):
        calls["pin_catalog_loads"] += 1
        return load_pin_catalog(*args, **kwargs)

    monkeypatch.setattr(pins, "load_pins", counted_pin_catalog)

    def counted_registry(comparison_rows=None):
        calls["registry_builds"] += 1
        return registry_builder(comparison_rows)

    counted_registry.cache_clear = registry_builder.cache_clear
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", counted_registry
    )
    build_resolver = leaderboard_module._build_identity_resolver

    def counted_resolver(*args, **kwargs):
        calls["resolvers"] += 1
        return build_resolver(*args, **kwargs)

    monkeypatch.setattr(
        leaderboard_module, "_build_identity_resolver", counted_resolver
    )
    try:
        rows = [_row(source_id, observation_id)]
        results = tuple(
            leaderboard_module.leaderboard(rows, feedstock="all")
            for _ in range(7)
        )
        assert all("total" in result for result in results)
        resolver = leaderboard_module._default_panel_identity_resolver()
        assert comparison_key in resolver.independent_identities
        assert requested_source_sets == [None, (source_id,)]
        assert calls == {
            "observation_loads": 2,
            "identity_index_builds": 2,
            "registry_builds": 1,
            "comparison_passes": 1,
            "resolvers": 1,
            "pin_catalog_loads": 0,
        }
        comparison_key = "synthetic-sidecar-alias-replaced"
        sidecar.write_text(
            json.dumps(
                {"reference_id": observation_id, "comparison_key": comparison_key}
            )
            + "\n",
            encoding="utf-8",
        )
        replacement = leaderboard_module._default_panel_identity_resolver()
        assert replacement is not resolver
        assert comparison_key in replacement.independent_identities
        assert "synthetic-sidecar-alias-first" not in replacement.independent_identities
        assert requested_source_sets == [None, (source_id,)]
        assert calls == {
            "observation_loads": 2,
            "identity_index_builds": 2,
            "registry_builds": 2,
            "comparison_passes": 2,
            "resolvers": 2,
            "pin_catalog_loads": 0,
        }
    finally:
        cached_resolver.cache_clear()
        registry_builder.cache_clear()
        cached_index.cache_clear()


def _write_complete_synthetic_panel_store(
    root: Path,
    independent_observation_id: str,
    *,
    public_observation_id: str | None = None,
    public_locator_record: str | None = None,
) -> None:
    from simulator.battery import migrate, reality_panel

    panel_sources = reality_panel.load_reality_panel()
    independent_source = next(
        source.source_id
        for source in panel_sources
        if source.exposure_class == "independent"
    )
    works = {}
    experiments = {}
    observations = {}
    experiments_by_work = {}
    observations_by_source = {}
    for index, panel_source in enumerate(panel_sources):
        work_id = f"synthetic-panel-store-work-{index}"
        experiment_id = f"{work_id}::experiment::one"
        observation_id = (
            independent_observation_id
            if panel_source.source_id == independent_source
            else f"synthetic-panel-store-observation-{index}"
        )
        work = F.work(work_id)
        experiment = F.tabulation_experiment(experiment_id, work_id)
        observation = F.observation(
            observation_id,
            experiment_id,
            F.psat_identity("Na"),
            Decimal("1"),
            source_id=panel_source.source_id,
        )
        works[work_id] = work
        experiments[experiment_id] = experiment
        observations[observation_id] = observation
        experiments_by_work[work_id] = [experiment_id]
        observations_by_source[panel_source.source_id] = [observation_id]
    if public_observation_id is not None or public_locator_record is not None:
        public_source = "synthetic-public-source"
        work_id = "synthetic-public-work"
        experiment_id = f"{work_id}::experiment::one"
        observation_id = public_observation_id or "synthetic-public-observation"
        observation = F.observation(
            observation_id,
            experiment_id,
            F.psat_identity("Na"),
            Decimal("1"),
            source_id=public_source,
        )
        if public_locator_record is not None:
            observation = replace(
                observation, locator=F.loc(record=public_locator_record)
            )
        works[work_id] = F.work(work_id)
        experiments[experiment_id] = F.tabulation_experiment(
            experiment_id, work_id
        )
        observations[observation_id] = observation
        experiments_by_work[work_id] = [experiment_id]
        observations_by_source[public_source] = [observation_id]
    migrate.write_outputs(
        migrate.MigrationResult(
            works=works,
            experiments=experiments,
            observations=observations,
            experiments_by_work=experiments_by_work,
            observations_by_source=observations_by_source,
        ),
        root,
    )


def test_store_observations_preserve_entries_on_round_trip(tmp_path: Path) -> None:
    import pickle
    from copy import copy, deepcopy
    from dataclasses import asdict, dataclass
    from simulator.battery.migrate import _StoreObservations

    entries = {"one": 1, "two": 2}
    store = _StoreObservations(entries, root=tmp_path)

    @dataclass
    class Payload:
        observations: dict

    assert asdict(Payload(store))["observations"] == entries
    assert store.copy() == entries
    for result in (copy(store), deepcopy(store), pickle.loads(pickle.dumps(store))):
        assert result == entries
        assert result.root == tmp_path


@pytest.mark.parametrize("path", [
    "leaderboard", "payload-summary", "payload-report", "catalog-summary",
    "catalog-report", "context-summary", "context-report", "legacy-report",
    "score-cli", "score-fresh", "score-measured", "cache-smoke", "cache-equivalence",
    "score-inputs", "score-stream", "residual-writer", "score-run",
    "pin-failures", "empty-store", "empty-catalog", "panel", "partition",
    "public-observations", "panel-report", "explicit-root", "cached-index", "checker",
    "plain-index", "nonempty-plain-index",
    "plain-context-summary", "plain-context-report",
    "other-root-context-summary", "other-root-context-report",
    "default-context-summary", "default-context-report",
])
def test_vapour_evidence_root_invariant(tmp_path: Path, monkeypatch, path: str) -> None:
    from scripts import battery_cache_equivalence, cache_smoke
    from simulator.battery import reality_panel as panel
    from simulator.battery.migrate import _StoreObservations
    from simulator.battery.pins import VAPOUR_PINS

    root = tmp_path / "store"
    _write_complete_synthetic_panel_store(
        root, "independent", public_observation_id="kems-012-sossi-2019",
        public_locator_record="richter-et-al-2007",
    )
    context = score_module.load_score_context(root)
    store = context.observations
    plain = dict(store)
    if path.startswith(("plain-context-", "other-root-context-")):
        context = replace(context, observations=plain)
    if path.startswith("default-context-"):
        # A context built without a root holds the checkout default; its store wins.
        context = score_module.ScoreContext({}, {}, store)
    # The data's own root wins over a different explicit root.
    explicit_root = tmp_path if path.startswith("other-root-") else root
    empty = _StoreObservations(root=root)
    battery = root / "data" / "battery"
    battery.mkdir(exist_ok=True)
    (battery / "residuals.jsonl").write_text('{"kind":"battery_store_stamp","residual_format":2}\n')
    pins = [
        PinBandRecord(
            key=f"{ref}::p_sat::vapour::mass_spec", old_key=ref,
            aliases=(ref, f"{source}::{ref}"), evidence=str(VAPOUR_PINS),
            expected_outcome="match",
        )
        for species, source in (
            ("K", "kems-012-sossi-2019"), ("Mg", "richter-et-al-2007"),
            ("SiO", "richter-et-al-2007"),
        )
        for ref in (f"vapour_rail_validation_pins::{species}::mass_spec",)
    ]
    # Stop at the real constructed resolver, before unrelated scoring or output.
    class Built(Exception):
        pass

    init = panel._RealityPanelIdentityResolver.__init__

    def capture(self, *args, **kwargs):
        init(self, *args, **kwargs)
        raise Built(self)

    monkeypatch.setattr(panel._RealityPanelIdentityResolver, "__init__", capture)
    if path == "residual-writer":
        monkeypatch.setattr(score_module, "derive_store_stamp", lambda _root=None: {})
    if path in {"score-fresh", "score-measured"}:
        monkeypatch.setattr(
            scorer_cli, "_write_compilation_comparisons_jsonl", lambda *_args, **_kwargs: None
        )
    spec = tmp_path / "slice.json"
    if path == "cache-equivalence":
        spec.write_text(json.dumps({"root": str(root)}))
    if path == "checker":
        monkeypatch.setattr(pin_sidecar_cli, "ROOT", root)
        (battery / "compilation-comparisons.jsonl").write_text("")
        (battery / "pins.yaml").write_text("{}")
    payload = (
        dict(observations=plain, catalog=store)
        if path.startswith("catalog-") else dict(observations=store)
    )
    summary = tmp_path / "summary.json"
    calls = {
        "leaderboard": lambda: leaderboard((), catalog=store),
        "payload-summary": lambda: score_module.write_headline_summary_from_payloads_json(
            (), summary, engines=(), **payload
        ),
        "payload-report": lambda: render_score_report_from_payloads(
            (), hostname="test", engines=(), output_directory=tmp_path, **payload
        ),
        "context-summary": lambda: score_module.write_headline_summary_json(
            (), summary, context=context, engines=(), root=explicit_root
        ),
        "context-report": lambda: score_module.render_score_report(
            (), context=context, engines=(), root=explicit_root
        ),
        "legacy-report": lambda: _render_score_report_from_payloads_legacy(
            (), context=context, engines=()
        ),
        "score-cli": lambda: scorer_cli.main(["--root", str(root), "--report-only"]),
        "score-fresh": lambda: scorer_cli.main(
            ["--root", str(root), "--engines", "internal-analytical"]
        ),
        "score-measured": lambda: scorer_cli.main(
            ["--root", str(root), "--measured-headline", "--engines", "internal-analytical"]
        ),
        "cache-smoke": lambda: cache_smoke._smoke_identity_inputs(context, root),
        "cache-equivalence": lambda: battery_cache_equivalence.main([str(spec)]),
        "score-inputs": lambda: panel._build_reality_panel_identity_inputs(
            plain, catalog=store, identity_index=_observation_source_index(plain)
        ),
        "score-run": lambda: _score_store_to_jsonl(
            context, summary, root=root, catalog=store, engines=()
        ),
        "checker": lambda: pin_sidecar_cli.main(
            ["--residuals", str(battery / "residuals.jsonl")]
        ),
        "score-stream": lambda: score_module._ResidualJsonlStream(
            summary, observations=plain, catalog=store, identity_index={}
        ),
        "residual-writer": lambda: score_module.write_residuals_jsonl(
            (), plain, summary, root=root
        ),
        "pin-failures": lambda: pin_failures([], pins, observations=store),
        "empty-store": lambda: pin_failures([], pins, observations=empty),
        "empty-catalog": lambda: pin_failures([], pins, observations=plain, catalog=empty),
        "panel": lambda: decide_reality_panel((), observations=plain, catalog=store),
        "partition": lambda: partition_panel_rows((), observations=plain, catalog=store),
        "public-observations": lambda: panel.public_observations(plain, catalog=store),
        "panel-report": lambda: reality_panel_report_payloads((), observations=store, engines=()),
        "explicit-root": lambda: leaderboard_module._build_default_panel_identity_resolver(
            root=root, catalog=plain
        ),
        "nonempty-plain-index": lambda: _build_identity_resolver(
            store, identity_index=dict(_observation_source_index(plain))
        ),
        "plain-index": lambda: _build_identity_resolver(
            store, identity_index=_observation_source_index(plain)
        ),
        "cached-index": lambda: _build_identity_resolver(
            plain, identity_index=_load_reality_panel_observation_index(root)[1]
        ),
    }
    evidence = root / "data" / VAPOUR_PINS.name
    for present in (False, True):
        evidence.write_bytes(VAPOUR_PINS.read_bytes() if present else b"species: {}\n")
        call = path.replace("plain-context-", "context-").replace("catalog-", "payload-")
        call = call.removeprefix("other-root-").replace("default-context-", "context-")
        with pytest.raises(Built) as caught:
            calls[call]()
        resolver = caught.value.args[0]
        assert resolver.observation_sources.root == root
        assert bool(resolver._vapour_aliases) == present
        # An empty store has no observation to publish even with valid refs.
        expected = "public" if present and path != "empty-store" else "unresolvable"
        assert [resolver.source_class(pin) for pin in pins] == [expected] * 3


def test_payload_writers_resolve_vapour_pins_from_store_not_destination(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery.pins import VAPOUR_PINS

    root = tmp_path / "store"
    _write_complete_synthetic_panel_store(
        root,
        "synthetic-independent",
        public_observation_id="kems-012-sossi-2019",
        public_locator_record="richter-et-al-2007",
    )
    evidence = root / "data" / VAPOUR_PINS.name
    evidence.write_bytes(VAPOUR_PINS.read_bytes())
    observations = score_module.load_score_context(root).observations
    keys = {
        f"vapour_rail_validation_pins::{species}::mass_spec"
        for species in ("K", "Mg", "SiO")
    }
    pins = [pin for pin in load_pins()["pin_band_records"] if pin.old_key in keys]
    assert len(pins) == 3
    resolutions = []
    build = score_module._score_report_identity_resolver

    def capture(*args, **kwargs):
        resolver = build(*args, **kwargs)
        resolutions.append(tuple(resolver.source_class(pin) for pin in pins))
        return resolver

    monkeypatch.setattr(score_module, "_score_report_identity_resolver", capture)
    for directory in (root / "data" / "battery", tmp_path):
        directory.mkdir(exist_ok=True)
        score_module.write_headline_summary_from_payloads_json(
            (), directory / "summary.json", engines=(), observations=observations
        )
        report = render_score_report_from_payloads(
            (), engines=(), hostname="fixture", observations=observations,
            catalog=observations, pin_failures=[pin_to_plain(pin) for pin in pins],
            output_directory=directory,
        )
        assert all(pin.key in report for pin in pins)
    assert resolutions == [("public",) * 3] * 4

    # The checkout still has the refs. A store without them must fail closed.
    evidence.unlink()
    score_module.write_headline_summary_from_payloads_json(
        (), tmp_path / "summary.json", engines=(), observations=observations
    )
    assert resolutions[-1] == ("unresolvable",) * 3


def test_default_resolver_tracks_redirected_vapour_evidence(
    tmp_path: Path, monkeypatch, fresh_default_panel_identity_resolver
) -> None:
    source = "kems-012-sossi-2019"
    pin = next(
        record for record in load_pins()["pin_band_records"]
        if record.old_key == "vapour_rail_validation_pins::K::mass_spec"
    )
    _write_complete_synthetic_panel_store(
        tmp_path, "synthetic-independent", public_observation_id=source
    )
    evidence = tmp_path / "data" / "vapour_rail_validation_pins.yaml"
    refs = []
    validation = {"pinned_residual_dex": 1, "evidence_refs": refs}
    payload = {"species": {"K": {"validations": {"mass_spec": validation}}}}
    evidence.write_text(json.dumps(payload))
    monkeypatch.setattr(leaderboard_module, "ROOT", tmp_path)

    missing = leaderboard_module._default_panel_identity_resolver()
    assert missing.resolve(pin).source_class == "unresolvable"
    refs.append(f"data/literature/extracts/{source}.yaml")
    evidence.write_text(json.dumps(payload))
    restored = leaderboard_module._default_panel_identity_resolver()
    assert restored is not missing
    assert restored.resolve(pin).source_class == "public"


def test_default_resolver_cache_tracks_diverged_registry_store(
    tmp_path: Path,
    monkeypatch,
    fresh_default_panel_identity_resolver,
) -> None:
    from simulator.battery import migrate

    leaderboard_root = tmp_path / "leaderboard-root"
    registry_root = tmp_path / "registry-root"
    monkeypatch.setattr(leaderboard_module, "ROOT", leaderboard_root)
    monkeypatch.setattr(migrate, "REPO_ROOT", registry_root)

    first_identity = "synthetic-registry-cache-observation-first"
    replacement_identity = "synthetic-registry-cache-observation-replacement-long"
    _write_complete_synthetic_panel_store(leaderboard_root, first_identity)
    _write_complete_synthetic_panel_store(registry_root, first_identity)
    first_resolver = leaderboard_module._default_panel_identity_resolver()
    assert first_identity in first_resolver.independent_identities

    _write_complete_synthetic_panel_store(registry_root, replacement_identity)
    replacement_resolver = leaderboard_module._default_panel_identity_resolver()
    assert replacement_resolver is not first_resolver
    assert replacement_identity in replacement_resolver.independent_identities
    assert first_identity not in replacement_resolver.independent_identities


def test_archive_registry_uses_production_store_without_loader_stubs(
    tmp_path: Path,
    monkeypatch,
    fresh_default_panel_identity_resolver,
) -> None:
    from simulator.battery import migrate

    root = tmp_path / "production-store"
    observation_id = "synthetic-archive-registry-observation"
    _write_complete_synthetic_panel_store(root, observation_id)
    monkeypatch.setattr(migrate, "REPO_ROOT", root)
    monkeypatch.setattr(leaderboard_module, "ROOT", root)

    workspace_comparison_key = "synthetic-workspace-only-comparison-key"
    comparison_path = root / "data" / "battery" / "compilation-comparisons.jsonl"
    comparison_path.write_text(
        json.dumps(
            {
                "reference_id": observation_id,
                "comparison_key": workspace_comparison_key,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    row = {
        "key": workspace_comparison_key,
        "reference": workspace_comparison_key,
        "status": "refused",
        "rail": "synthetic-rail",
        "candidate_request": {"engine": "synthetic-engine"},
    }
    residuals = tmp_path / "residuals.jsonl"
    residuals.write_text(
        json.dumps({"kind": "battery_store_stamp", "residual_format": 2, "revision": "synthetic"})
        + "\n"
        + json.dumps(row)
        + "\n",
        encoding="utf-8",
    )
    archive = tmp_path / "production-store-archive.tgz"
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(residuals, arcname="data/battery/residuals.jsonl")

    comparison_rows, has_comparison_member = (
        leaderboard_module._archive_comparison_rows(archive)
    )
    assert comparison_rows == ()
    assert not has_comparison_member
    with leaderboard_module._open_residual_jsonl(archive) as source_rows_stream:
        source_rows = tuple(
            leaderboard_module._iter_residual_jsonl_rows(
                source_rows_stream, archive
            )
        )
    assert len(source_rows) == 1
    resolver = leaderboard_module._default_panel_identity_resolver(
        catalog=None,
        comparison_rows=comparison_rows,
    )
    assert observation_id in resolver.independent_identities
    public_rows, withheld_rows = partition_panel_rows(
        source_rows, resolver=resolver, catalog=resolver.observations
    )
    assert resolver.source_class(source_rows[0]) == "unresolvable"
    assert public_rows == ()
    assert len(withheld_rows) == 1


def test_archive_registry_ignores_workspace_comparison_member(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import migrate, reality_panel
    from simulator.battery import leaderboard as leaderboard_module

    root = tmp_path / "workspace"
    battery = root / "data" / "battery"
    battery.mkdir(parents=True)
    sidecar = battery / "compilation-comparisons.jsonl"
    sidecar.write_text(
        json.dumps(
            {
                "reference_id": "synthetic-independent-observation",
                "comparison_key": "synthetic-workspace-only-comparison-key",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    independent_source = "synthetic-independent-source"
    independent_id = "synthetic-independent-observation"
    catalog = {
        independent_id: SimpleNamespace(
            source_id=independent_source,
            observation_id=independent_id,
            experiment_id="synthetic-work::experiment::one",
            locator=None,
            provenance=None,
        )
    }
    monkeypatch.setattr(migrate, "REPO_ROOT", root)
    monkeypatch.setattr(leaderboard_module, "ROOT", root)
    monkeypatch.setattr(
        leaderboard_module,
        "load_config_bundle",
        lambda _root=None, **_kwargs: SimpleNamespace(feedstocks={}),
    )
    monkeypatch.setattr(migrate, "load_aliases", lambda _path=None: {})
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                independent_source, "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel,
        "_load_reality_panel_observation_index",
        lambda _root, sources=None: (
            catalog,
            reality_panel._observation_source_index(catalog),
        ),
    )
    reality_panel._independent_identity_registry.cache_clear()

    row = {
        "key": "synthetic-workspace-only-comparison-key",
        "reference": "synthetic-workspace-only-comparison-key",
        "status": "refused",
        "rail": "synthetic-rail",
        "candidate_request": {"engine": "synthetic-engine"},
    }
    archive = tmp_path / "archive-without-comparison-member.tgz"
    residuals = tmp_path / "residuals.jsonl"
    residuals.write_text(
        json.dumps({"kind": "battery_store_stamp", "residual_format": 2, "revision": "synthetic"})
        + "\n"
        + json.dumps(row)
        + "\n",
        encoding="utf-8",
    )
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(residuals, arcname="data/battery/residuals.jsonl")

    original_builder = leaderboard_module._build_default_panel_identity_resolver
    built_resolvers = []

    def build_resolver(**kwargs):
        resolver = original_builder(**kwargs)
        built_resolvers.append(resolver)
        return resolver

    monkeypatch.setattr(
        leaderboard_module,
        "_build_default_panel_identity_resolver",
        build_resolver,
    )
    reality_panel._independent_identity_registry.cache_clear()
    json_output = tmp_path / "archive-with-workspace-link.json"
    assert leaderboard_module.main(
        [
            "--archive",
            str(archive),
            "--feedstock",
            "all",
            "--format",
            "json",
            "--out",
            str(json_output),
        ]
    ) == 0
    json_payload = json.loads(json_output.read_text(encoding="utf-8"))
    assert built_resolvers[-1].source_class(row) == "unresolvable"
    assert json_payload["notices"] == [
        {
            "kind": "archive_comparison_member_missing",
            "reason": "archive_comparison_member_missing",
            "assumption": (
                "classified without comparison links; ids unresolvable "
                "without them are withheld"
            ),
        }
    ]
    assert "synthetic-workspace-only-comparison-key" not in json.dumps(json_payload)
    assert independent_id not in json.dumps(json_payload)

    sidecar.unlink()
    reality_panel._independent_identity_registry.cache_clear()
    markdown_output = tmp_path / "archive-without-workspace-link.md"
    assert leaderboard_module.main(
        [
            "--archive",
            str(archive),
            "--feedstock",
            "all",
            "--format",
            "md",
            "--out",
            str(markdown_output),
        ]
    ) == 0
    assert built_resolvers[-1].source_class(row) == "unresolvable"
    assert (
        "Notice (archive_comparison_member_missing): classified without "
        "comparison links; ids unresolvable without them are withheld."
        in markdown_output.read_text(encoding="utf-8")
    )


def test_independent_registry_signature_tracks_loader_paths_when_roots_diverge(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import migrate, reality_panel

    root = tmp_path / "store-root"
    battery = root / "data" / "battery"
    battery.mkdir(parents=True)
    (battery / "compilation-comparisons.jsonl").write_text(
        "", encoding="utf-8"
    )
    external = tmp_path / "loader-inputs"
    external.mkdir()
    manifest_path = external / "reality-panel.yaml"
    aliases_path = external / "ALIASES.yaml"
    aliases_path.write_text("aliases: {}\n", encoding="utf-8")
    independent_source = "synthetic-independent-source"
    independent_id = "synthetic-independent-observation"
    catalog = {
        independent_id: SimpleNamespace(
            source_id=independent_source,
            observation_id=independent_id,
            experiment_id="synthetic-work::experiment::one",
            locator=None,
            provenance=None,
        )
    }

    def write_manifest(exposure: str) -> None:
        manifest_path.write_text(
            "panel_id: reality-panel-v1\nsources:\n"
            f"  - source_id: {independent_source}\n"
            f"    openimcc_exposure: {exposure}\n"
            "    basis: synthetic cache invalidation fixture\n",
            encoding="utf-8",
        )

    write_manifest("diagnosis-exposed")
    monkeypatch.setattr(migrate, "REPO_ROOT", root)
    monkeypatch.setattr(migrate, "ALIASES_PATH", aliases_path)
    monkeypatch.setattr(reality_panel, "_MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(
        reality_panel,
        "_load_reality_panel_observation_index",
        lambda _root, sources=None: (
            catalog,
            reality_panel._observation_source_index(catalog),
        ),
    )
    reality_panel._independent_identity_registry.cache_clear()

    assert independent_id not in reality_panel._independent_identity_registry()
    write_manifest("independent")
    assert independent_id in reality_panel._independent_identity_registry()
    aliases_path.write_text(
        "aliases:\n  synthetic-registry-alias: "
        f"{independent_id}\n",
        encoding="utf-8",
    )

    assert "synthetic-registry-alias" in reality_panel._independent_identity_registry()
