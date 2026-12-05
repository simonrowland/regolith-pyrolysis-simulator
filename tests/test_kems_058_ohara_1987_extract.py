"""Evidence-class and lineage pin for Ohara et al. (1987)."""

from copy import deepcopy
from pathlib import Path

import yaml

from simulator.battery.enums import Engine, EvidenceClass
from tests.battery.factories import migrate_one_extract
from simulator.battery.score import predict_with_engine


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/kems-058-ohara-1987.yaml"
OBSERVATION_ID = "ohara_1987_p4o10_sat_janaf_1643k"


def test_janaf_extrapolation_is_model_derived_with_printed_lineage() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    source_row = next(
        row
        for row in document["species"]["P4O10"]["observations"]
        if row["observation_id"] == OBSERVATION_ID
    )
    values = source_row["values"]
    assert values["method_class"] == "model_derived"
    assert values["evidence_class"] == "model_derived"
    assert values["T_K"] == 1643.0
    assert values["p_atm"] == 700
    assert "attribution" not in values

    derivation = values["derivation"]
    assert derivation["raw_inputs"]["state"] == {
        "tag": "value",
        "value": "not_printed",
    }
    assert derivation["method"]["locator"] == {
        "page": 3,
        "published_page": 1338,
        "pdf_page_index": 2,
        "section": "2.3",
        "equation": "7-8",
    }
    assert derivation["references"] == [
        "Reference [8]: JANAF Thermochemical Tables, NSRDS-NBS (1971), Supplement (1974)."
    ]

    migrator = migrate_one_extract(ROOT, EXTRACT, index={}, aliases={})
    migrator.finalize()
    assert not migrator.result.validation.hard_issues
    migrated = migrator.result.observations[
        f"{document['source_id']}::{OBSERVATION_ID}"
    ]
    assert migrated.evidence.class_.value is EvidenceClass.MODEL_DERIVED


def test_pure_p4o10_reservoir_migrates_and_removing_it_restores_refusal(
    tmp_path: Path,
) -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    source_row = next(
        row
        for row in document["species"]["P4O10"]["observations"]
        if row["observation_id"] == OBSERVATION_ID
    )
    values = source_row["values"]
    assert values["reservoir_as_printed"] == "P4O10(s)"
    pin = next(
        sample
        for sample in document["fidelity_samples"]
        if sample.get("path", "").endswith("values.reservoir_as_printed")
    )
    assert pin["value"] == "P4O10(s)"
    assert pin["locator"]["published_page"] == 1338
    assert pin["locator"]["pdf_page_index"] == 1
    assert pin["locator"]["section"] == "2.2"

    migrator = migrate_one_extract(ROOT, EXTRACT, index={}, aliases={})
    migrator.finalize()
    migrated = migrator.result.observations[
        f"{document['source_id']}::{OBSERVATION_ID}"
    ]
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
    mutated_row = mutated_migrator.result.observations[
        f"{document['source_id']}::{OBSERVATION_ID}"
    ]
    prediction = predict_with_engine(Engine.VAPOROCK, mutated_row)
    assert prediction.refusal_detail["reason"] == (
        "composition_not_stated_pure_reservoir"
    )
