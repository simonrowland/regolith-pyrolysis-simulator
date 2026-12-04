"""Pure condensed-phase reservoir pin for Kambayashi et al. (1985)."""

from copy import deepcopy
from pathlib import Path

import yaml

from simulator.battery.enums import Engine
from simulator.battery.migrate import REPO_ROOT
from simulator.battery.score import predict_with_engine
from tests.battery.factories import migrate_one_extract


EXTRACT = REPO_ROOT / "data/literature/extracts/kems-057-kambayashi-1985.yaml"
OBSERVATION_ID = "kambayashi_1985_p4o10_sat_janaf_extrapolated"


def test_pure_p4o10_reservoir_migrates_and_removing_it_restores_refusal(
    tmp_path: Path,
) -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    source_row = next(
        row
        for row in document["species"]["P4O10"]["observations"]
        if row["observation_id"] == OBSERVATION_ID
    )
    assert source_row["values"]["reservoir_as_printed"] == "P4O10(s)"
    pin = next(
        sample
        for sample in document["fidelity_samples"]
        if sample.get("path", "").endswith("values.reservoir_as_printed")
    )
    assert pin["value"] == "P4O10(s)"

    migrator = migrate_one_extract(REPO_ROOT, EXTRACT, index={}, aliases={})
    migrator.finalize()
    migrated = next(
        row
        for row in migrator.result.observations.values()
        if row.observation_id.startswith(f"{document['source_id']}::{OBSERVATION_ID}")
    )
    assert migrated.identity.reservoir.is_value
    assert migrated.identity.reservoir.value.formula == "P4O10"
    prediction = predict_with_engine(Engine.VAPOROCK, migrated)
    assert prediction.refusal_detail.get("reason") != (
        "composition_not_stated_pure_reservoir"
    )

    mutated = deepcopy(document)
    mutated_values = next(
        row
        for row in mutated["species"]["P4O10"]["observations"]
        if row["observation_id"] == OBSERVATION_ID
    )["values"]
    for field in ("reservoir_formula", "reservoir", "reservoir_as_printed"):
        mutated_values.pop(field)
    mutated["fidelity_samples"] = [
        sample
        for sample in mutated["fidelity_samples"]
        if not sample.get("path", "").endswith("values.reservoir_as_printed")
    ]
    root = tmp_path / "mutated"
    path = root / "data/literature/extracts" / EXTRACT.name
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump(mutated, sort_keys=False), encoding="utf-8")
    mutated_migrator = migrate_one_extract(root, path, index={}, aliases={})
    mutated_migrator.finalize()
    mutated_row = next(
        row
        for row in mutated_migrator.result.observations.values()
        if row.observation_id.startswith(f"{document['source_id']}::{OBSERVATION_ID}")
    )
    prediction = predict_with_engine(Engine.VAPOROCK, mutated_row)
    assert prediction.refusal_detail["reason"] == (
        "composition_not_stated_pure_reservoir"
    )
