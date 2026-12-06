from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from simulator.battery.enums import Engine, ExecutionState
from simulator.battery.score import predict_with_engine
from tests.battery.factories import migrate_one_extract


ROOT = Path(__file__).resolve().parents[1]
SOURCE_ID = "kems-138-bischof-2023"
EXTRACT = ROOT / "data/literature/extracts" / f"{SOURCE_ID}.yaml"


def _observations(document: dict) -> dict[str, dict]:
    return {
        row["observation_id"]: row
        for species in document["species"].values()
        for row in species["observations"]
    }


def _assert_sc456_evidence(document: dict) -> None:
    rows = _observations(document)
    attribution = "Petsalakis et al. [41] and FACTSG, as named by Table 10."
    for observation_id in (
        "bischof_2023_table10_gao_ab_initio",
        "bischof_2023_table10_gao_ab_initio_deep4_quoted",
    ):
        values = rows[observation_id]["values"]
        assert values["method_class"] == "quoted_attributed"
        assert values["attribution"] == attribution

    model = rows["bischof_2023_table13_ga2o_2nd_law_factsage"]
    assert model["values"]["method_class"] == "model_derived"
    assert model["derivation"]["method"]["locator"]["equation"] == "27–30"
    assert model["derivation"]["references"] == [
        "Hultgren et al. [39]",
        "Chaplygin [37]",
        "Medvedev et al. [38]",
    ]
    assert model["derivation"]["raw_inputs"]["state"]["value"] == "not_printed"


def test_sc456_attributions_and_model_class_are_pinned_with_isolated_migration() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    _assert_sc456_evidence(document)

    reverted = deepcopy(document)
    _observations(reverted)["bischof_2023_table13_ga2o_2nd_law_factsage"]["values"][
        "method_class"
    ] = "quoted_attributed"
    with pytest.raises(AssertionError):
        _assert_sc456_evidence(reverted)

    migrator = migrate_one_extract(ROOT, EXTRACT, index={}, aliases={})
    migrator.finalize()
    result = migrator.result
    assert not result.registry_issues
    assert result.validation is not None
    assert not result.validation.hard_issues


def test_pure_oxide_reservoir_migrates_and_removing_it_restores_refusal(tmp_path) -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    expected = {
        "bischof_2023_psat_ga_1752k": "Ga2O3",
        "bischof_2023_psat_gao_1752k": "Ga2O3",
        "bischof_2023_psat_ga2o_1752k": "Ga2O3",
        "bischof_2023_table12_in_psat_this_work": "In2O3",
        "bischof_2023_psat_in_1611k": "In2O3",
        "bischof_2023_psat_ino_1611k": "In2O3",
        "bischof_2023_table12_in2o_psat_this_work": "In2O3",
        "bischof_2023_psat_in2o_1611k": "In2O3",
    }
    rows = _observations(document)
    for observation_id, formula in expected.items():
        reservoir = rows[observation_id]["reservoir"]
        assert reservoir["formula"] == formula
        assert reservoir["phase"] == "cr"
        if formula == "Ga2O3":
            assert reservoir["polymorph"] == {"tag": "value", "value": "beta"}
        else:
            assert reservoir["polymorph"] == {
                "tag": "unknown",
                "reason": "source does not state the In2O3 polymorph",
            }
    polymorph_source = rows["bischof_2023_psat_ga_1752k"]["values"]
    assert polymorph_source["reservoir_polymorph_as_printed"] == "β-Ga2O3"
    polymorph_locator = polymorph_source["reservoir_polymorph_locator"]
    assert polymorph_locator["published_page"] == 1
    assert polymorph_locator["pdf_page_index"] == 1
    assert polymorph_locator["note"] == (
        "Among the five, the only stable form throughout the whole temperature "
        "range to the melting point of 2013 K is β-Ga2O3,"
    )
    assert polymorph_locator["source_path"] == (
        "text/kems-138-bischof-2023/pdftotext-layout.txt"
    )
    assert polymorph_locator["source_sha256"] == (
        "f34351e1772fe29760f7653f074117f2e4e40f56d60275bed3fb14cb067dcdf1"
    )
    pin = next(
        sample
        for sample in document["fidelity_samples"]
        if sample.get("path", "").endswith(
            "point_conditions.composition.state.reason"
        )
    )
    assert pin["value"] == "pure (>99.9%) Ga2O3"
    assert pin["locator"] == {
        "page": 2,
        "published_page": 2,
        "section": "2.1. Knudsen Effusion Mass Spectrometry (KEMS)",
        "note": "The authors report loading approximately 40 mg of pure (>99.9%) Ga2O3 powder.",
        "source_path": "text/kems-138-bischof-2023/pdftotext-layout.txt",
        "source_sha256": "f34351e1772fe29760f7653f074117f2e4e40f56d60275bed3fb14cb067dcdf1",
    }
    assert (
        rows["bischof_2023_psat_ga_1752k"]["values"]["points"][0][
            "point_conditions"
        ]["composition"]["state"]["reason"]
        == "pure (>99.9%) Ga2O3"
    )

    migrator = migrate_one_extract(
        ROOT,
        EXTRACT,
        index={document["source_id"]: dict(document["source"])},
        aliases={},
    )
    migrator.finalize()
    migrated = next(
        row for row in migrator.result.observations.values()
        if "bischof_2023_psat_ga_1752k" in row.observation_id
    )
    assert migrated.identity.reservoir.is_value
    assert migrated.identity.reservoir.value.formula == "Ga2O3"
    assert migrated.identity.reservoir.value.phase.value == "cr"
    assert migrated.identity.reservoir.value.polymorph.value.value == "beta"
    with_reservoir = predict_with_engine(Engine.VAPOROCK, migrated)
    assert with_reservoir.execution.state is not ExecutionState.NOT_PROBED
    assert (
        with_reservoir.refusal_detail is None
        or with_reservoir.refusal_detail.get("reason")
        != "composition_not_stated_pure_reservoir"
    )

    mutated = deepcopy(document)
    _observations(mutated)["bischof_2023_psat_ga_1752k"].pop("reservoir")
    root = tmp_path / "mutated"
    path = root / "data/literature/extracts" / EXTRACT.name
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump(mutated, sort_keys=False), encoding="utf-8")
    mutated_migrator = migrate_one_extract(
        root,
        path,
        index={mutated["source_id"]: dict(mutated["source"])},
        aliases={},
    )
    mutated_migrator.finalize()
    mutated_row = next(
        row for row in mutated_migrator.result.observations.values()
        if "bischof_2023_psat_ga_1752k" in row.observation_id
    )
    prediction = predict_with_engine(Engine.VAPOROCK, mutated_row)
    assert prediction.refusal_detail["reason"] == "composition_not_stated_pure_reservoir"
