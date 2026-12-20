"""Printed uncertainty coverage for MS2000-044 Table 1 activities."""

from __future__ import annotations

from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from simulator.battery.enums import UncertaintyKind
from simulator.battery.identity import quantity_token
from simulator.battery.score import _printed_uncertainty_band
from tests.battery.factories import (
    assert_v2_relative_printed_band,
    migrate_one_extract,
    patch_uncertainty_parser_to_lower_range_bound,
)


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/kems-ms2000-044.yaml"
V2_EXTRACT = ROOT / "data/literature/extracts-v2/kems-ms2000-044.yaml"

NO_UNCERTAINTY_LOCATOR_NOTE = "Table 1 states no uncertainty for this point."
RELATIVE_RANGE_NOTE = (
    'PDF p. 6: "do not exceed the experimental error (1-3%)." '
    "d-489: upper bound of the printed range."
)
DISCREPANCY_LOCATOR_NOTE = (
    "Experimental and model entries differ by two decades as printed; "
    "neither is altered."
)
EXPECTED_TABLE1_ACTIVITY_CELLS = {
    ("Na2O", "Na2O-SiO2"): (
        ("0.805", "1473", "7.19e-10", "7.13e-10"),
        ("0.753", "1273", "5.29e-11", "5.35e-11"),
        ("0.709", "1673", "3.24e-08", "3.24e-08"),
        ("0.671", "1173", "4.67e-11", "4.72e-11"),
        ("0.625", "1573", "7.63e-08", "7.65e-08"),
        ("0.573", "1473", "1.02e-07", "1.01e-07"),
        ("0.524", "1573", "1.53e-06", "1.56e-06"),
        ("0.477", "1373", "1.32e-06", "1.31e-06"),
        ("0.43", "1473", "1.83e-05", "1.83e-05"),
        ("0.405", "1423", "2.01e-05", "1.98e-05"),
        ("0.382", "1383", "2.43e-05", "2.44e-05"),
        ("0.349", "1373", "8.62e-05", "8.55e-05"),
    ),
    ("K2O", "K2O-SiO2"): (
        ("0.892", "1723", "8.981e-11", "8.92e-11"),
        ("0.848", "1573", "1.45e-11", "1.47e-11"),
        ("0.811", "1173", "2.5e-15", "2.47e-13"),
        ("0.77", "1073", "1.87e-16", "1.87e-16"),
        ("0.722", "1323", "1.15e-12", "1.14e-12"),
        ("0.722", "1673", "8.8e-10", "8.71e-10"),
        ("0.674", "1373", "7.54e-11", "7.41e-11"),
        ("0.63", "1323", "5.84e-10", "5.77e-10"),
        ("0.63", "1523", "2.01e-08", "1.98e-08"),
        ("0.591", "1323", "1.35e-09", "1.33e-09"),
        ("0.543", "1473", "3.5e-08", "3.48e-08"),
        ("0.5", "1473", "5.38e-08", "5.32e-08"),
    ),
    ("SiO2", "Na2O-SiO2"): (
        ("0.805", "1473", "0.86", "0.854"),
        ("0.753", "1273", "0.735", "0.729"),
        ("0.709", "1673", "0.536", "0.537"),
        ("0.671", "1173", "0.342", "0.337"),
        ("0.625", "1573", "0.199", "0.196"),
        ("0.573", "1473", "0.0703", "0.0698"),
        ("0.524", "1573", "0.0204", "0.0201"),
        ("0.477", "1373", "0.00175", "0.00177"),
        ("0.43", "1473", "0.00038", "0.000383"),
        ("0.405", "1423", "0.000138", "0.00014"),
        ("0.382", "1383", "4.76e-05", "4.73e-05"),
        ("0.349", "1373", "3.77e-06", "3.8e-06"),
    ),
    ("SiO2", "K2O-SiO2"): (
        ("0.892", "1723", "0.88", "0.878"),
        ("0.848", "1573", "0.808", "0.809"),
        ("0.811", "1173", "0.745", "0.737"),
        ("0.77", "1073", "0.597", "0.601"),
        ("0.722", "1323", "0.381", "0.384"),
        ("0.722", "1673", "0.389", "0.394"),
        ("0.674", "1373", "0.101", "0.101"),
        ("0.63", "1323", "0.0187", "0.019"),
        ("0.63", "1523", "0.0267", "0.0264"),
        ("0.591", "1323", "0.0111", "0.0112"),
        ("0.543", "1473", "0.00969", "0.00961"),
        ("0.5", "1473", "0.00644", "0.00652"),
    ),
}


def _class_quote_activity_rows(document: dict) -> list[tuple[str, dict]]:
    return [
        (formula, row)
        for formula, body in document["species"].items()
        for row in body["observations"]
        if row["observation_id"].endswith("_class_quote_r2")
        and row["type"] == "activity_coefficient"
    ]


def _v2_class_quote_activity_rows(document: dict) -> list[dict]:
    return [
        row
        for row in document["observations"]
        if row["observation_id"].endswith("_class_quote_r2")
    ]


def _assert_class_quote_source_pins(target_rows: list[tuple[str, dict]]) -> None:
    cells: dict[tuple[str, str], list[tuple[str, str, str, str]]] = defaultdict(list)
    for formula, row in target_rows:
        values = row["values"]
        cells[(formula, values["system"])].append(
            (
                f"{values['x_SiO2_as_published']:g}",
                f"{row['T_range_K'][0]:g}",
                str(values["activity"]),
                str(values["model_activity"]),
            )
        )
    assert {key: tuple(value) for key, value in cells.items()} == (
        EXPECTED_TABLE1_ACTIVITY_CELLS
    )

    discrepancy_id = "ms2000_044_k2o_activity_xsio2_0811_t1173_class_quote_r2"
    assert sum(formula == "SiO2" for formula, _row in target_rows) == 24
    for formula, source in target_rows:
        note = source["locator"].get("note")
        expected_note = (
            DISCREPANCY_LOCATOR_NOTE
            if source["observation_id"] == discrepancy_id
            else NO_UNCERTAINTY_LOCATOR_NOTE
        )
        assert note == expected_note


def test_class_quote_table1_activities_migrate_without_decision_bands() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    target_rows = _class_quote_activity_rows(document)
    assert len(target_rows) == 48
    assert Counter(formula for formula, _row in target_rows) == {
        "K2O": 12,
        "Na2O": 12,
        "SiO2": 24,
    }
    range_context = (
        'PDF p. 6 reports the authors\' aggregate comparison as “do not exceed '
        'the experimental error (1-3%).” Table 1 prints an exception at K2O '
        'x(SiO2)=0.811, 1173 K: 2.50e-15 experimental vs 2.47e-13 model. '
        "This aggregate range is not a per-row uncertainty statement and "
        "remains source context pending a ruling on per-row bands."
    )
    assert range_context in document["extraction"]["method"]
    assert "all 48" not in document["extraction"]["method"]
    source_by_id = {
        row["observation_id"]: row for _formula, row in target_rows
    }
    discrepancy_id = "ms2000_044_k2o_activity_xsio2_0811_t1173_class_quote_r2"
    assert discrepancy_id in source_by_id, (
        f"Missing KEMS Table 1 observation {discrepancy_id}"
    )
    assert source_by_id[discrepancy_id]["locator"]["note"] == (
        "Experimental and model entries differ by two decades as printed; "
        "neither is altered."
    )
    _assert_class_quote_source_pins(target_rows)
    for _formula, source in target_rows:
        assert source.get("uncertainty") is None
        assert source["locator"]["page"] == 22
        assert source["locator"]["table"] == "1"

    migrator = migrate_one_extract(
        ROOT,
        EXTRACT,
        index={document["source_id"]: dict(document["source"])},
        aliases={},
    )
    migrator.finalize()
    assert not migrator.result.registry_issues

    for _formula, source in target_rows:
        migrated = migrator.result.observations[
            f"{document['source_id']}::{source['observation_id']}"
        ]
        assert migrated.uncertainty.kind is UncertaintyKind.NONE
        assert migrated.locator is not None
        assert migrated.locator.page == 22
        assert migrated.locator.table == "1"
        source_note = source["locator"]["note"]
        assert source_note
        assert source_note in migrated.locator.note
        assert migrated.value.point == Decimal(str(source["values"]["activity"]))
        quantity = quantity_token(migrated.identity)
        assert quantity is not None
        resolution = _printed_uncertainty_band(
            quantity,
            migrated.uncertainty,
            migrated.value.point,
            source_observation=migrated,
        )
        assert resolution.band is None

    v2_document = yaml.safe_load(V2_EXTRACT.read_text(encoding="utf-8"))
    v2_rows = _v2_class_quote_activity_rows(v2_document)
    assert len(v2_rows) == 48
    assert Counter(row["evidence"]["class"]["value"] for row in v2_rows) == {
        "measured_direct": 24,
        "model_derived": 24,
    }
    assert all(
        not row.get("provenance", {}).get("duplicate_of_observation_id")
        for row in v2_rows
    )
    relative_bands = set()
    for source in v2_rows:
        assert source["locator"]["page"] == 22
        assert source["locator"]["table"] == "1"
        resolution = assert_v2_relative_printed_band(
            source,
            expected_note=RELATIVE_RANGE_NOTE,
        )
        relative_bands.add(resolution.band.value)
    assert len(relative_bands) == 1


def test_source_note_and_measurement_mutations_are_rejected() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    target_rows = _class_quote_activity_rows(document)
    target_rows[0][1]["locator"]["note"] = ""
    with pytest.raises(AssertionError):
        _assert_class_quote_source_pins(target_rows)

    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    target_rows = _class_quote_activity_rows(document)
    target_rows[0][1]["values"]["activity"] = "deliberately changed"
    with pytest.raises(AssertionError):
        _assert_class_quote_source_pins(target_rows)


def test_v2_relative_band_rejects_lower_range_bound_mutation(monkeypatch) -> None:
    document = yaml.safe_load(V2_EXTRACT.read_text(encoding="utf-8"))
    row = _v2_class_quote_activity_rows(document)[0]
    patch_uncertainty_parser_to_lower_range_bound(monkeypatch)
    with pytest.raises(AssertionError):
        assert_v2_relative_printed_band(row, expected_note=RELATIVE_RANGE_NOTE)
