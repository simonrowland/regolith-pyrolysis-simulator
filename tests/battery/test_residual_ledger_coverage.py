"""Residual ledger keeps every selected store row, or a typed refusal.

Red at d89649a90c: Pankratz 1984 and Kelley 1960 rows are withheld because a
series-cell reference or a ``quantity_unknown`` / ``none`` key does not resolve,
and Borisov non-MELTS engines are omitted before ``_predict_phase_row`` can
refuse them. Held-out reality-panel sources stay withheld. Internal-consistency
ledgers stay unscored.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from simulator.battery import score as score_module
from simulator.battery.compilation_tier import (
    _UnroutedEngines,
    _compilation_engines_for_scoring,
    _iter_compilation_series_cells,
)
from simulator.battery.enums import (
    AdmissionStatus,
    Engine,
    EvidenceClass,
    ExecutionState,
    RefusalReason,
)
from simulator.battery.identity import quantity_token
from simulator.battery.migrate import (
    _load_migrated_observations,
    iter_observation_store_paths,
    load_yaml,
    observation_matches_source_tokens,
    path_matches_source_tokens,
)
from simulator.battery.reality_panel import (
    _build_reality_panel_identity_inputs,
    load_reality_panel,
    partition_panel_rows,
)
from simulator.battery.records import Execution
from simulator.battery.score import (
    ENGINE_CHANNELS,
    REPO_ROOT,
    SCORE_ENGINE_SET,
    EnginePrediction,
    ScoreContext,
    _refusal_diagnostic_references,
    comparison_candidates,
    diagnostic_references,
    is_internal_consistency,
    load_score_context,
    rail_for_quantity,
    residual_key,
    score_store,
)
from simulator.battery.score_run import _score_store_to_jsonl

_TOKENS = (
    "pankratz-1984-usbm-b677",
    "kelley-1960-usbm-b584",
    "borisov-veksler-2021",
)
_BORISOV_IDS = (
    "borisov-veksler-2021-k-fe-supplement::borisov_2021_excluded_row_100_al2o3",
    "borisov-veksler-2021-k-fe-supplement::borisov_2021_excluded_row_100_cao",
    "borisov-veksler-2021-k-fe-supplement::borisov_2021_excluded_row_100_na2o",
)


def _origins_for(tokens: tuple[str, ...]) -> dict[str, str]:
    origins: dict[str, str] = {}
    literature = REPO_ROOT / "data" / "literature"
    for directory in (literature / "extracts-v2", literature / "observations-v2"):
        if not directory.is_dir():
            continue
        for path in iter_observation_store_paths(directory):
            if not path_matches_source_tokens(path, directory, tokens):
                continue
            document = load_yaml(path)
            if not isinstance(document, dict):
                continue
            origin_key = str(path.relative_to(directory))
            for raw in document.get("observations") or []:
                if not isinstance(raw, dict) or not raw.get("observation_id"):
                    continue
                observation_id = str(raw["observation_id"])
                raw_source = raw.get("source_id")
                if not observation_matches_source_tokens(
                    observation_id,
                    None if raw_source is None else str(raw_source),
                    tokens,
                ):
                    continue
                origins[observation_id] = origin_key
    return origins


def _ledger_payload(cell, engine: Engine) -> dict[str, object]:
    identity = cell.identity
    quantity = quantity_token(identity) if identity is not None else None
    formula = ""
    temperature = None
    if identity is not None and getattr(identity, "species", None) is not None:
        formula = identity.species.formula or ""
    temperature_state = getattr(identity, "temperature_K", None)
    if temperature_state is not None and getattr(temperature_state, "is_value", False):
        temperature = temperature_state.value
    rail = rail_for_quantity(quantity, species_formula=formula)
    return {
        "reference": cell.observation_id,
        "key": residual_key(
            reference_id=cell.observation_id,
            quantity=quantity,
            engine=engine,
            rail=rail,
            temperature_K=temperature,
        ),
        "status": "refused",
        "score_eligible": False,
        "execution": {"state": "not_probed"},
        "candidate_request": {
            "engine": engine.value,
            "experiment_id": cell.experiment_id,
            "quantity": None if quantity is None else quantity.value,
            "channel": "x",
        },
    }


def _selected(context: ScoreContext) -> dict:
    selected = {}
    for observation in (
        *comparison_candidates(context),
        *diagnostic_references(context),
        *_refusal_diagnostic_references(context),
    ):
        selected.setdefault(observation.observation_id, observation)
    return selected


@pytest.fixture(scope="module")
def affected_store():
    observations = _load_migrated_observations(REPO_ROOT, _TOKENS)
    origins = _origins_for(_TOKENS)
    context = ScoreContext(
        works={},
        experiments={},
        observations=observations,
        origins=origins,
        root=REPO_ROOT,
    )
    identity = _build_reality_panel_identity_inputs(
        observations,
        catalog=observations,
        comparison_rows=(),
        identity_index=context._reality_panel_identity_index,
    )
    return {
        "observations": observations,
        "origins": origins,
        "context": context,
        "identity": identity,
        "held_out": {
            source.source_id
            for source in load_reality_panel()
            if source.exposure_class == "independent"
        },
    }


def _context_for(store, observation) -> ScoreContext:
    return ScoreContext(
        works={},
        experiments={},
        observations={observation.observation_id: observation},
        origins={
            observation.observation_id: store["origins"][observation.observation_id]
        },
        root=REPO_ROOT,
    )


def _written_references(path: Path) -> set[str]:
    import json

    found: set[str] = set()
    partial = path.with_name(path.name + ".partial")
    for line in partial.read_text(encoding="utf-8").splitlines():
        payload = json.loads(line)
        reference = payload.get("reference")
        if isinstance(reference, str):
            found.add(reference)
    return found


def _visible_record_count(path: Path) -> int:
    """Body rows plus stamp withhold counts. A silent drop is zero."""

    import json

    from simulator.battery.score import is_store_stamp_payload

    # The stream writer leaves a .partial file. write_residuals_jsonl writes
    # the final path and does not leave a partial.
    ledger = path if path.is_file() else path.with_name(path.name + ".partial")
    body = 0
    withheld = 0
    for line in ledger.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        if is_store_stamp_payload(payload):
            for row in payload.get("panel_withheld") or ():
                withheld += int(row["count"])
            continue
        body += 1
    return body + withheld


def test_pankratz_and_kelley_quantity_unknown_rows_reach_the_ledger(
    affected_store, tmp_path: Path
) -> None:
    observations = affected_store["observations"]
    parents = [
        observations["pankratz-1984-usbm-b677:table-0001"],
        observations["pankratz-1984-usbm-b677:table-0002"],
        observations["pankratz-1984-usbm-b677:table-0003"],
        observations["kelley-1960-usbm-b584:table-001"],
    ]
    for parent in parents:
        assert quantity_token(parent.identity) is None
        path = tmp_path / f"{parent.observation_id.replace(':', '_')}.jsonl"
        _score_store_to_jsonl(
            _context_for(affected_store, parent),
            path,
            catalog={parent.observation_id: parent},
            engines=(Engine.ALPHAMELTS,),
            _build_reality_panel=False,
        )
        assert parent.observation_id in _written_references(path)
        assert _visible_record_count(path) > 0


def test_pankratz_series_cell_resolves_through_its_parent(affected_store) -> None:
    observations = affected_store["observations"]
    parent = observations["pankratz-1984-usbm-b677:table-0007:H_minus_H298"]
    origin = affected_store["origins"][parent.observation_id]
    cells = list(_iter_compilation_series_cells(parent, origin))
    assert len(cells) > 1
    cell = cells[0]
    assert cell.observation_id not in affected_store["context"]._reality_panel_identity_index.exact
    engines = _compilation_engines_for_scoring(
        SCORE_ENGINE_SET,
        cell,
        origin,
        production_scoring=True,
    )
    assert engines
    public, held = partition_panel_rows(
        (_ledger_payload(cell, engines[0]),),
        resolver=affected_store["identity"].resolver,
        catalog=observations,
    )
    assert held == ()
    assert len(public) == 1


def test_series_cell_parent_walk_mutation_withholds_the_row(
    affected_store, monkeypatch
) -> None:
    import simulator.battery.reality_panel as reality_panel

    observations = affected_store["observations"]
    parent = observations["pankratz-1984-usbm-b677:table-0007:H_minus_H298"]
    origin = affected_store["origins"][parent.observation_id]
    cell = next(_iter_compilation_series_cells(parent, origin))
    engine = _compilation_engines_for_scoring(
        SCORE_ENGINE_SET, cell, origin, production_scoring=True
    )[0]
    row = _ledger_payload(cell, engine)

    def without_parent(value: str) -> tuple[str, ...]:
        if "::" not in value and ":T=" not in value and not value.startswith("engine:"):
            return (value,)
        return reality_panel_original(value)

    reality_panel_original = reality_panel._normalized_identity_values
    monkeypatch.setattr(reality_panel, "_normalized_identity_values", without_parent)
    public, held = partition_panel_rows(
        (row,),
        resolver=affected_store["identity"].resolver,
        catalog=observations,
    )
    assert public == ()
    assert held == (row,)


def test_borisov_non_melts_engines_are_typed_refusals(
    affected_store, tmp_path: Path
) -> None:
    from tests.battery.factories import tabulation_experiment

    observations = affected_store["observations"]
    for observation_id in _BORISOV_IDS:
        observation = observations[observation_id]
        # A missing experiment is referential_integrity and returns before
        # _predict_phase_row. Production scorecards carry the experiment.
        experiment = tabulation_experiment(experiment_id=observation.experiment_id)
        context = _context_for(affected_store, observation)
        context = type(context)(
            works=context.works,
            experiments={experiment.experiment_id: experiment},
            observations=context.observations,
            origins=context.origins,
            root=context.root,
        )
        path = tmp_path / f"{observation_id.replace(':', '_')}.jsonl"
        _score_store_to_jsonl(
            context,
            path,
            catalog={observation.observation_id: observation},
            engines=(Engine.VAPOROCK, Engine.NASA_CEA_9),
            _build_reality_panel=False,
        )
        partial = path.with_name(path.name + ".partial")
        text = partial.read_text(encoding="utf-8")
        assert observation.observation_id in text
        assert RefusalReason.ENGINE_DOES_NOT_REPORT_PHASE_COMPOSITION.value in text
        assert text.count(observation.observation_id) >= 2


def test_selected_store_rows_have_a_ledger_record(affected_store) -> None:
    """Production selection with zero ledger rows is a d-460 miss.

    Exemption: independent held-out panel sources, and internal-consistency
    ledgers (no engine can be called). Rows absent from the selection are not
    in the candidate queue.
    """

    context = affected_store["context"]
    origins = affected_store["origins"]
    observations = affected_store["observations"]
    held_out = affected_store["held_out"]
    silent: list[str] = []
    exempt: list[str] = []
    for observation in _selected(context).values():
        source = observation.source_id or ""
        origin = origins.get(observation.observation_id)
        if source in held_out or is_internal_consistency(origin):
            exempt.append(observation.observation_id)
            continue
        wrote = False
        for cell in _iter_compilation_series_cells(observation, origin):
            engines = _compilation_engines_for_scoring(
                SCORE_ENGINE_SET,
                cell,
                origins.get(getattr(cell, "observation_id", ""), origin),
                production_scoring=True,
            )
            if isinstance(engines, _UnroutedEngines):
                # The scorer writes one UNSUPPORTED /
                # compilation-thermo-unrouted residual for this cell.
                wrote = True
                break
            if not engines:
                continue
            public, held = partition_panel_rows(
                (_ledger_payload(cell, engines[0]),),
                resolver=affected_store["identity"].resolver,
                catalog=observations,
            )
            if public and not held:
                wrote = True
                break
        if not wrote:
            silent.append(observation.observation_id)
    assert silent == []
    assert exempt == []


def test_every_held_out_row_gets_a_record_from_each_engine(monkeypatch) -> None:
    """Held-out sources are exempt above, so the scorer itself is asked here.

    Five admitted quoted-attributed rows of such a source once left
    ``score_store`` with neither a residual nor a refusal. Selection, routing
    and the scoring loop are the production ones; only the engine call is
    replaced. Assertions carry counts, never held-out rows.
    """

    def refuse(engine, _observation, *_args, **_kwargs) -> EnginePrediction:
        return EnginePrediction(
            engine=engine,
            channel=ENGINE_CHANNELS[engine],
            execution=Execution(state=ExecutionState.NOT_PROBED),
            refusal_reason=RefusalReason.UNSUPPORTED,
            refusal_detail={"reason": "test_engine_not_called"},
        )

    monkeypatch.setattr(score_module, "_score_predict_with_engine", refuse)
    held_out = {
        source.source_id
        for source in load_reality_panel()
        if source.exposure_class == "independent"
    }
    context = load_score_context(sources=tuple(sorted(held_out)))
    live = {
        observation_id: observation
        for observation_id, observation in context.observations.items()
        if observation.source_id in held_out
        and observation.admission.status
        in {AdmissionStatus.ADMITTED, AdmissionStatus.PENDING}
    }
    quoted = sum(
        observation.evidence.class_.is_value
        and observation.evidence.class_.value is EvidenceClass.QUOTED_ATTRIBUTED
        for observation in live.values()
    )
    assert quoted > 0, "the class that was dropped is no longer in this sample"
    for engines in ((Engine.OPENIMCC,), SCORE_ENGINE_SET):
        residuals, _candidates = score_store(
            context, engines=engines, include_diagnostics=True
        )
        recorded = {
            (residual.reference, residual.candidate_request.engine)
            for residual in residuals
            if residual.numeric is not None or residual.refusal is not None
        }
        missing = sum(
            (observation_id, engine) not in recorded
            for observation_id in live
            for engine in engines
        )
        assert missing == 0


def _first_unrouted_pankratz_cell(store):
    observations = store["observations"]
    origins = store["origins"]
    for observation_id in sorted(observations):
        if not observation_id.startswith("pankratz-1984-usbm-b677:"):
            continue
        observation = observations[observation_id]
        origin = origins.get(observation_id)
        for cell in _iter_compilation_series_cells(observation, origin):
            engines = _compilation_engines_for_scoring(
                SCORE_ENGINE_SET,
                cell,
                origins.get(cell.observation_id, origin),
                production_scoring=True,
            )
            if isinstance(engines, _UnroutedEngines):
                return observation, cell, engines
    raise AssertionError("Pankratz 1984 has no empty thermochemistry route")


def _assert_pankratz_empty_route_is_a_typed_refusal(store, tmp_path: Path) -> None:
    from tests.battery.factories import tabulation_experiment

    observation, cell, engines = _first_unrouted_pankratz_cell(store)
    assert engines.declines
    experiment = tabulation_experiment(experiment_id=observation.experiment_id)
    context = _context_for(store, observation)
    context = type(context)(
        works=context.works,
        experiments={experiment.experiment_id: experiment},
        observations=context.observations,
        origins=context.origins,
        root=context.root,
    )
    path = tmp_path / "pankratz-empty-route.jsonl"
    _score_store_to_jsonl(
        context,
        path,
        catalog={observation.observation_id: observation},
        engines=SCORE_ENGINE_SET,
        _build_reality_panel=False,
    )
    partial = path.with_name(path.name + ".partial")
    text = partial.read_text(encoding="utf-8")
    assert cell.observation_id in text
    assert "compilation-thermo-unrouted" in text


def test_pankratz_empty_thermo_route_is_a_typed_refusal(
    affected_store, tmp_path: Path, monkeypatch
) -> None:
    import simulator.battery.score as score

    def engine_must_not_be_called(*_args, **_kwargs):
        raise AssertionError("empty thermochemistry route called an engine")

    monkeypatch.setattr(score, "predict_with_engine", engine_must_not_be_called)
    _assert_pankratz_empty_route_is_a_typed_refusal(affected_store, tmp_path)


def test_plain_empty_route_mutation_drops_the_pankratz_cell(
    affected_store, tmp_path: Path, monkeypatch
) -> None:
    """Returning a plain empty tuple is the d89649a90c drop."""

    import simulator.battery.compilation_tier as compilation_tier

    original = compilation_tier._compilation_engines_for_scoring

    def silent_empty(*args, **kwargs):
        routed = original(*args, **kwargs)
        if isinstance(routed, compilation_tier._UnroutedEngines):
            return ()
        return routed

    monkeypatch.setattr(
        compilation_tier, "_compilation_engines_for_scoring", silent_empty
    )
    with pytest.raises(AssertionError):
        _assert_pankratz_empty_route_is_a_typed_refusal(affected_store, tmp_path)


def _panel_observation(source_id: str, observation_id: str):
    from decimal import Decimal

    from tests.battery import factories

    # Finalize reads identity.quantity. A namespace with identity None crashes
    # there, which is not a withheld row.
    return factories.observation(
        observation_id,
        f"{source_id}::experiment",
        factories.psat_identity("SiO", T_K=Decimal("1800")),
        Decimal("1"),
        source_id=source_id,
    )


def _assert_writer_counts_withheld_rows(tmp_path: Path, monkeypatch) -> None:
    """A withheld store row is a typed stamp record, never a silent zero."""

    import json

    from simulator.battery import reality_panel
    from simulator.battery.score import (
        ScoreContext,
        _ResidualJsonlStream,
        is_store_stamp_payload,
    )
    from tests.battery import factories

    held_source = "synthetic-independent-source"
    public_source = "synthetic-public-source"
    held_id = "synthetic-independent-observation"
    public_id = "synthetic-public-observation"
    missing_id = "not-in-catalog"
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                held_source, "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel,
        "_independent_identity_registry",
        lambda *_args, **_kwargs: frozenset({held_source, held_id}),
    )
    held = _panel_observation(held_source, held_id)
    public = _panel_observation(public_source, public_id)
    observations = {held_id: held, public_id: public}
    identity = _build_reality_panel_identity_inputs(
        observations,
        catalog=observations,
        comparison_rows=(),
    )

    def payload(reference: str, key: str) -> dict[str, object]:
        return {
            "reference": reference,
            "key": key,
            "status": "refused",
            "score_eligible": False,
            "candidate_request": {"engine": "internal-analytical"},
        }

    # A key that is not a catalog identity marks the whole row unresolvable.
    held_row = payload(held_id, held_id)
    missing_row = payload(missing_id, missing_id)
    public_row = payload(public_id, public_id)
    assert identity.resolver.source_class(held_row) == "held-out"
    assert identity.resolver.source_class(missing_row) == "unresolvable"
    assert identity.resolver.source_class(public_row) == "public"

    stamp = {
        "kind": "battery_store_stamp",
        "revision": "fixture",
        "rows_in": 0,
        "observations": 0,
        "works": 0,
        "experiments": 0,
        "queue": 0,
        "hard_issues": 0,
    }
    path = tmp_path / "withheld.jsonl"
    stream = _ResidualJsonlStream(
        path,
        root=tmp_path,
        store_stamp=stamp,
        identity_inputs=identity,
    )
    for row in (held_row, missing_row, public_row):
        stream.append_payload_line(
            json.dumps(row, sort_keys=True).encode("utf-8")
        )
    assert stream.panel_withheld_counts.get(
        reality_panel.PANEL_WITHHOLD_HELD_OUT
    ) == 1, "withheld row produced no residual record"
    assert (
        stream.panel_withheld_counts.get(reality_panel.PANEL_WITHHOLD_UNRESOLVABLE)
        == 1
    ), "withheld row produced no residual record"
    stream.finalize(
        context=ScoreContext({}, {}, observations, root=tmp_path),
        engines=(),
    )
    stream.flush()
    text = path.with_name(path.name + ".partial").read_text(encoding="utf-8")
    assert held_id not in text
    assert missing_id not in text
    assert public_id in text
    assert reality_panel.PANEL_WITHHOLD_HELD_OUT in text
    assert reality_panel.PANEL_WITHHOLD_UNRESOLVABLE in text
    assert _visible_record_count(path) == stream.input_count == 3
    first = json.loads(text.splitlines()[0])
    assert is_store_stamp_payload(first)
    assert first["panel_withheld"] == reality_panel.panel_withheld_records(
        stream.panel_withheld_counts
    )

    panel = reality_panel.reality_panel_report_payloads(
        (held_row, missing_row, public_row),
        resolver=identity.resolver,
        engines=(),
    )
    assert panel is not None
    assert panel["withheld_counts"] == {
        reality_panel.PANEL_WITHHOLD_HELD_OUT: 1,
        reality_panel.PANEL_WITHHOLD_UNRESOLVABLE: 1,
    }
    markdown = "\n".join(reality_panel.reality_panel_markdown_lines(panel))
    assert reality_panel.PANEL_WITHHOLD_HELD_OUT in markdown
    assert held_id not in markdown
    assert missing_id not in markdown

    direct = tmp_path / "direct.jsonl"
    from simulator.battery import score as score_module

    monkeypatch.setattr(
        score_module, "derive_store_stamp", lambda _root=None: dict(stamp)
    )
    write_residuals_jsonl = score_module.write_residuals_jsonl
    write_residuals_jsonl(
        (
            factories.residual(
                held_id, held_id, experiment_id=held.experiment_id
            ),
            factories.residual(missing_id, missing_id),
            factories.residual(
                public_id, public_id, experiment_id=public.experiment_id
            ),
        ),
        {},
        direct,
        root=tmp_path,
        catalog=observations,
    )
    direct_text = direct.read_text(encoding="utf-8")
    assert held_id not in direct_text
    assert missing_id not in direct_text
    assert public_id in direct_text
    direct_stamp = json.loads(direct_text.splitlines()[0])
    assert direct_stamp["panel_withheld"] == first["panel_withheld"]
    assert _visible_record_count(direct) == 3


def test_withheld_store_row_is_a_typed_record(tmp_path: Path, monkeypatch) -> None:
    _assert_writer_counts_withheld_rows(tmp_path, monkeypatch)


def test_silent_withhold_mutation_emits_zero_records(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import reality_panel

    def silent(counts, source_class):
        return reality_panel.panel_withhold_reason(source_class)

    monkeypatch.setattr(reality_panel, "record_panel_withhold", silent)
    with pytest.raises(AssertionError, match="withheld row produced no residual record"):
        _assert_writer_counts_withheld_rows(tmp_path, monkeypatch)


# JANAF rows live under compilations-janaf/janaf-<element>.yaml. The
# source id is not in that path, so the loader token is the path token.
_RECOVERY_PATH_TOKENS = {
    "nist-janaf-4th": "janaf",
}
_RECOVERY_SOURCES = (
    "nist-janaf-4th",
    "pankratz-1984-usbm-b677",
    "pankratz-1987-usbm-b689",
    "pankratz-1994-usbm-b696",
    "robie-hemingway-1995-usgs-b2131",
    "robie-hemingway-fisher-1978-usgs-b1452",
    "robie-waldbaum-1968-usgs-b1259",
    "kelley-king-1961-usbm-b592",
    "kelley-1960-usbm-b584",
    "borisov-veksler-2021",
)
_GREEN_ROUTING = "d89649a90c2948e44ae550079212849a416c86fa"


@pytest.fixture(scope="module")
def green_compilation_tier(tmp_path_factory):
    """d896 routing loaded beside the tip module. No engine calls."""

    import importlib.util
    import subprocess
    import sys

    directory = tmp_path_factory.mktemp("d896-compilation-tier")
    path = directory / "compilation_tier_d896.py"
    path.write_bytes(
        subprocess.check_output(
            ["git", "show", f"{_GREEN_ROUTING}:simulator/battery/compilation_tier.py"],
            cwd=REPO_ROOT,
        )
    )
    module_name = "compilation_tier_d896_w1212b1410int"
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Dataclass string annotations look up the class module. The lookup
    # misses, and the class body raises, unless the module is registered
    # before exec.
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(module_name, None)
        path.unlink(missing_ok=True)


def _route_class(routed, origin: str | None) -> str:
    if type(routed).__name__ == "_UnroutedEngines":
        return "refused"
    if routed:
        return "routed"
    if is_internal_consistency(origin):
        return "internal"
    return "silent"


def _recovery_counts(scoring, observations, origins) -> dict[str, int]:
    counts = {
        "cells": 0,
        "routed": 0,
        "refused": 0,
        "silent": 0,
        "internal": 0,
        "observations": 0,
        "silent_observations": 0,
    }
    for observation in observations.values():
        origin = origins.get(observation.observation_id)
        cell_counts = {"routed": 0, "refused": 0, "silent": 0, "internal": 0}
        for cell in _iter_compilation_series_cells(observation, origin):
            cell_origin = origins.get(cell.observation_id, origin)
            kind = _route_class(
                scoring(
                    SCORE_ENGINE_SET,
                    cell,
                    cell_origin,
                    production_scoring=True,
                ),
                cell_origin,
            )
            counts["cells"] += 1
            counts[kind] += 1
            cell_counts[kind] += 1
        counts["observations"] += 1
        if (
            cell_counts["routed"] == 0
            and cell_counts["refused"] == 0
            and cell_counts["silent"] > 0
        ):
            counts["silent_observations"] += 1
    return counts


def _emit_recovery(source_id: str, arm: str, counts: dict[str, int]) -> None:
    import sys
    import warnings

    line = (
        "RECOVERY w1212b1410int"
        f" source={source_id} arm={arm}"
        f" cells={counts['cells']} routed={counts['routed']}"
        f" refused={counts['refused']} silent={counts['silent']}"
        f" internal={counts['internal']}"
        f" observations={counts['observations']}"
        f" silent_observations={counts['silent_observations']}"
    )
    sys.__stdout__.write(line + "\n")
    sys.__stdout__.flush()
    # xdist does not forward a worker's disabled capture. The warning does.
    warnings.warn(line, UserWarning, stacklevel=1)


@pytest.mark.parametrize("source_id", _RECOVERY_SOURCES)
def test_recovery_routing_is_never_silent(
    source_id: str, green_compilation_tier, monkeypatch, capsys
) -> None:
    import simulator.battery.score as score

    def engine_must_not_be_called(*_args, **_kwargs):
        raise AssertionError("recovery census called an engine")

    monkeypatch.setattr(score, "predict_with_engine", engine_must_not_be_called)
    assert (
        green_compilation_tier._compilation_engines_for_scoring
        is not _compilation_engines_for_scoring
    )
    token = _RECOVERY_PATH_TOKENS.get(source_id, source_id)
    observations = _load_migrated_observations(REPO_ROOT, (token,))
    if source_id in _RECOVERY_PATH_TOKENS:
        # The path token is wider than the source id. Keep that source only.
        observations = {
            observation_id: observation
            for observation_id, observation in observations.items()
            if observation.source_id == source_id
        }
    origins = _origins_for((token,))
    origins = {
        observation_id: origin
        for observation_id, origin in origins.items()
        if observation_id in observations
    }
    assert observations, f"{source_id} loaded no observations"
    base = _recovery_counts(
        green_compilation_tier._compilation_engines_for_scoring,
        observations,
        origins,
    )
    tip = _recovery_counts(
        _compilation_engines_for_scoring, observations, origins
    )
    # fd capture swallows sys.__stdout__. disabled() is the stream the receipt keeps.
    with capsys.disabled():
        _emit_recovery(source_id, _GREEN_ROUTING, base)
        _emit_recovery(source_id, "tip", tip)
    assert base["cells"] == tip["cells"]
    assert tip["silent"] == 0
    assert tip["silent_observations"] == 0
