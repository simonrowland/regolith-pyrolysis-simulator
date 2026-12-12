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

from simulator.battery.compilation_tier import (
    _UnroutedEngines,
    _compilation_engines_for_scoring,
    _iter_compilation_series_cells,
)
from simulator.battery.enums import Engine, RefusalReason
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
from simulator.battery.score import (
    REPO_ROOT,
    SCORE_ENGINE_SET,
    ScoreContext,
    _refusal_diagnostic_references,
    comparison_candidates,
    diagnostic_references,
    is_internal_consistency,
    rail_for_quantity,
    residual_key,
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
