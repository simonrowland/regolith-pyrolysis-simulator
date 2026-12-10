from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from pathlib import Path

from scripts import source_battery_report
from simulator.battery.enums import Quantity
from simulator.battery.migrate import migrate
from tests.battery.factories import migrate_one_extract
from tools import validate_literature_extracts as validator


ROOT = Path(__file__).resolve().parents[1]
SID = "cohen-2004-open-system-chondrule-melting"
EXTRACT = ROOT / "data/literature/extracts" / f"{SID}.yaml"
OBSERVATION_ID = "cohen_2004_table2_ci_residue_series"
START_ID = "cohen_2004_table1_ci_like_starting_material"
START_SAMPLE_ID = "CI_like_material_this_study_wt_pct"


def test_cohen_table2_residue_rows_link_to_the_printed_start_and_conditions() -> None:
    document = validator.load_extract_yaml(EXTRACT)
    observation = document["species"]["Mg"]["observations"][0]
    start = next(
        row for row in document["species"]["Mg"]["context"]
        if row["observation_id"] == START_ID
    )
    assert observation["observation_id"] == OBSERVATION_ID
    assert observation["starting_composition_observation_id"] == START_ID
    assert start["type"] == "initial_composition"
    assert start["values"]["sample_id"] == START_SAMPLE_ID
    assert start["values"]["field_locators"]["sample_id"]["line_range"] == "1"
    residue_composition = observation["values"]["composition_wt_pct"]
    assert {
        key: value for key, value in residue_composition.items() if key != "locator"
    } == {
        "SiO2": "40.34", "Al2O3": "3.36", "TiO2": "0.08",
        "FeO": "25.72", "MnO": "0.28", "MgO": "28.05", "CaO": "2.17",
    }
    assert (
        residue_composition["locator"]["source_sha256"]
        == observation["locator"]["source_sha256"]
    )
    assert residue_composition["locator"]["line_range"] == "2"
    assert len(observation["values"]["series"]) == 6
    assert len(start["values"]["composition_wt_pct"]) == 11
    assert set(start["values"]["field_locators"]) == {
        *(f"composition_wt_pct.{oxide}" for oxide in start["values"]["composition_wt_pct"]),
        "total_wt_pct_as_printed",
        "sample_id",
    }
    assert set(observation["values"]["field_locators"]) == {
        *(
            f"composition_wt_pct.{oxide}"
            for oxide in observation["values"]["composition_wt_pct"]
            if oxide != "locator"
        ),
        "liquidus_C_as_published",
    }
    for point in observation["values"]["series"]:
        assert point["composition_id"] == START_SAMPLE_ID
        assert point["field_locators"]["composition_id"]["source_sha256"] == (
            "a5d250febf7adae5090d196304e2c97ac9699f74de880950429fd89cf2d701d7"
        )
        assert point["initial_mass_mg_as_printed"]
        assert point["field_locators"]["initial_mass_mg_as_printed"]["line_range"]
        assert point["T_C"] == "1580"
        assert point["mass_loss_pct"]
        assert point["point_conditions"]["duration_h"]["state"]["tag"] == "value"
        assert point["point_conditions"]["duration_h"]["locator"]["line_range"]
        assert point["locator"]["quotes_path"].endswith("/table2.csv")
        assert point["locator"]["row"] in {"1h", "2h", "4h", "6h", "12h", "18h"}
        for field_name, locator in point["field_locators"].items():
            assert locator["line_range"], field_name
            if locator.get("table"):
                assert locator.get("row") and locator.get("column"), field_name
            else:
                assert locator.get("section") == "2.1 Conditions for the Evaporation of CI Material"
    fidelity_samples = [
        sample for sample in document["fidelity_samples"]
        if sample.get("path", "").startswith(f"species.Mg.observations[{OBSERVATION_ID}]")
    ]
    assert fidelity_samples
    for sample in fidelity_samples:
        locator = sample["locator"]
        assert locator["line_range"]
        if locator.get("table"):
            assert locator.get("row") and locator.get("column")
        else:
            assert locator.get("section") == "2.1 Conditions for the Evaporation of CI Material"

    warnings = []
    errors = validator.validate_extract_document(
        document,
        expected_source_id=SID,
        pre_policy_ids=set(),
        check_fidelity_match=True,
        fidelity_warnings=warnings,
        artifact_root=ROOT,
    )
    assert not errors
    assert not [warning for warning in warnings if warning.kind == "uncovered_observation"]

    migrator = migrate_one_extract(ROOT, EXTRACT, index={}, aliases={})
    migrator.finalize()
    bench = next(
        bench for bench in migrator.result.benches.values()
        if bench.id.endswith("::bench::cohen-ci-deltech-furnace")
    )
    measurement = bench.temperature_measurement["sensor"]
    assert measurement.state.value.startswith("S-type thermocouple calibrated")
    assert measurement.locator is not None
    migrated = [row for row in migrator.result.observations.values() if row.source_id == SID]
    residues = [row for row in migrated if row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION]
    yields = [row for row in migrated if row.identity.quantity.value is Quantity.MASS_LOSS_FRACTION]
    assert len(residues) == 42
    assert len(yields) == 6
    for row in residues:
        assert row.identity.temperature_K.is_value
        assert row.identity.temperature_K.value == Decimal("1853.15")
        conditions = row.point_conditions or {}
        assert conditions["starting_composition"].locator is not None
        assert conditions["starting_composition"].state.is_value
        assert conditions["starting_composition"].state.value["SiO2"] == "30.69"
        assert conditions["starting_composition"].state.value["FeS"] == "20.27"
        assert conditions["starting_composition"].state.value["C"] == "3.77"
        assert conditions["temperature_C"].state.value == Decimal("1580")
        assert conditions["temperature_C"].locator is not None
        assert conditions["duration_h"].state.is_value
        assert conditions["duration_h"].locator is not None


def test_cohen_mutated_residue_cell_breaks_its_render_checked_pin() -> None:
    document = validator.load_extract_yaml(EXTRACT)
    mutated = deepcopy(document)
    mutated["species"]["Mg"]["observations"][0]["values"]["series"][0]["MgO_wt_pct"] = "999"

    assert any(
        "value mismatch" in error
        for error in validator.check_all_fidelity_samples_match(
            mutated, label="mutated Cohen 2004 residue cell"
        )
    )

    mutated_start = deepcopy(document)
    start = next(
        row for row in mutated_start["species"]["Mg"]["context"]
        if row["observation_id"] == START_ID
    )
    start["values"]["composition_wt_pct"]["SiO2"] = "999"
    assert any(
        "value mismatch" in error
        for error in validator.check_all_fidelity_samples_match(
            mutated_start, label="mutated Cohen 2004 starting oxide cell"
        )
    )


def test_cohen_extract_migrates_without_hard_issues(tmp_path) -> None:
    isolated = source_battery_report._isolated_source_root(
        SID,
        ROOT,
        tmp_path / "isolated",
    )
    result = migrate(isolated, write=False)

    assert result.validation is not None
    assert not result.validation.hard_issues, "\n".join(
        f"{issue.reason.value}: {issue.path}: {issue.detail}"
        for issue in result.validation.hard_issues
    )
