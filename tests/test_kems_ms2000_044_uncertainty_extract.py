"""Printed uncertainty coverage for MS2000-044 Table 1 activities."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from simulator.battery.enums import UncertaintyKind
from simulator.battery.identity import quantity_token
from simulator.battery.score import _printed_uncertainty_band
from tests.battery.factories import migrate_one_extract
from tests.helpers.literature_extract import assert_measured_values_match_green


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/kems-ms2000-044.yaml"


def test_class_quote_table1_activities_migrate_without_decision_bands() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    target_rows = [
        (formula, row)
        for formula, body in document["species"].items()
        for row in body["observations"]
        if row["observation_id"].endswith("_class_quote_r2")
        and row["type"] == "activity_coefficient"
    ]
    assert len(target_rows) == 48
    assert Counter(formula for formula, _row in target_rows) == {
        "K2O": 12,
        "Na2O": 12,
        "SiO2": 24,
    }
    range_context = (
        'PDF p. 6 says “do not exceed the experimental error (1-3%)”; this '
        "error-magnitude range covers all 48 Table 1 class_quote_r2 activity "
        "rows (12 Na2O, 12 K2O, 24 SiO2) and remains source context pending a "
        "ruling on per-row bands."
    )
    assert range_context in document["extraction"]["method"]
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
    for _formula, source in target_rows:
        assert source.get("uncertainty") is None
        assert source["locator"]["page"] == 22
        assert source["locator"]["table"] == "1"

    assert_measured_values_match_green(
        document,
        extract_path=EXTRACT,
        root=ROOT,
        observation_ids={row["observation_id"] for _formula, row in target_rows},
    )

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
        assert source["locator"]["note"] in migrated.locator.note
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


def test_green_value_comparison_rejects_a_mutated_measurement() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    row = next(
        row
        for body in document["species"].values()
        for row in body["observations"]
        if row["observation_id"].endswith("_class_quote_r2")
        and row["type"] == "activity_coefficient"
    )
    observation_id = row["observation_id"]
    row["values"]["activity"] = "deliberately changed"
    with pytest.raises(AssertionError, match="measured values changed from green"):
        assert_measured_values_match_green(
            document,
            extract_path=EXTRACT,
            root=ROOT,
            observation_ids={observation_id},
        )
