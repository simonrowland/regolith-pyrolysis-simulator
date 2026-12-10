"""Migration pins for Shimaoka and Nakamura (1989), Table 2."""

from decimal import Decimal
from pathlib import Path
from copy import deepcopy

from simulator.battery.enums import Quantity
from tests.battery.factories import migrate_one_extract
from tools import validate_literature_extracts as validator


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/shimaoka-nakamura-1989-nipr2-252.yaml"
START_ID = "shimaoka_1989_etter_l5_initial_oxide_composition"
START_SAMPLE_ID = "Etter_L5_mineral_chemistry"


def test_shimaoka_table_2_residue_values_migrate() -> None:
    migrator = migrate_one_extract(ROOT, EXTRACT, index={}, aliases={})
    migrator.finalize()

    observations = {
        observation.observation_id.split("::")[1]: observation
        for observation in migrator.result.observations.values()
    }
    assert len(observations) == 12
    run_37a = observations["shimaoka_1989_table2_run_37_a"]
    run_35a = observations["shimaoka_1989_table2_run_35_a"]

    # Table 2 (printed p. 258) reports 450 and 129 ppm Na for these runs.
    assert run_37a.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    assert run_37a.value.point == Decimal("450.0")
    assert run_35a.value.point == Decimal("129.0")
    assert run_37a.locator.published_page == run_35a.locator.published_page == 258
    assert run_37a.locator.table == run_35a.locator.table == "2"
    assert run_37a.point_conditions["temperature_C"].state.value == Decimal("1200")
    assert run_37a.point_conditions["duration_min"].state.value == Decimal("70")
    assert run_37a.point_conditions["total_pressure_torr_as_published"].state.value == "7.7 × 10^-6 torr"
    assert run_37a.point_conditions["atmosphere"].state.value == "vacuum"
    for observation in observations.values():
        assert observation.identity.temperature_K.is_value
        conditions = observation.point_conditions or {}
        temperature = conditions["temperature_C"]
        assert temperature.state.is_value
        assert temperature.locator is not None
        assert temperature.state.value == observation.identity.temperature_K.value - Decimal("273.15")
        for key in ("duration_min", "total_pressure_torr_as_published", "atmosphere"):
            assert conditions[key].state.is_value
            assert conditions[key].locator is not None

    document = validator.load_extract_yaml(EXTRACT)
    source_rows = document["species"]["Na"]["observations"]
    assert len(source_rows) == 12
    assert {row["observation_id"] for row in source_rows} == set(observations)
    for row in source_rows:
        migrated = observations[row["observation_id"]]
        assert row["locator"]["row"]
        assert migrated.identity.temperature_K.is_value
        conditions = migrated.point_conditions or {}
        starting_composition = conditions["starting_composition"]
        assert starting_composition.locator is not None
        assert starting_composition.locator.published_page == 256
        assert starting_composition.state.is_value
        assert starting_composition.state.value["FeO"] == "17.6"
        assert starting_composition.state.value["Na2O"] == "0.9"
        assert conditions["temperature_C"].state.value == Decimal(str(row["values"]["T_C"]))
        assert conditions["temperature_C"].locator is not None
        assert conditions["duration_min"].state.value == Decimal(str(row["values"]["duration_min"]))
        assert conditions["duration_min"].locator is not None
        for key in ("total_pressure_torr_as_published", "atmosphere"):
            assert conditions[key].state.is_value
            assert conditions[key].locator is not None
        assert row["values"]["weight_loss_pct"] is not None
    start = next(
        row for row in document["species"]["Na"]["context"]
        if row["observation_id"] == "shimaoka_1989_table1_starting_material_assays"
    )
    means = next(row for row in start["values"]["rows"]
                 if row["analyte"] == "Na" and row["replicate_or_statistic"] == "mean")
    assert (means["A_fine_wt_pct"], means["B_coarse_wt_pct"]) == (0.675, 0.586)
    initial_start = next(
        row for row in document["species"]["Na"]["context"]
        if row["observation_id"] == START_ID
    )
    assert initial_start["type"] == "initial_composition"
    assert initial_start["values"]["sample_id"] == START_SAMPLE_ID
    assert initial_start["values"]["composition_wt_pct"] == {
        "SiO2": "42.2", "TiO2": "0.1", "Al2O3": "2.4", "Cr2O3": "0.6",
        "CaO": "2.0", "FeO": "17.6", "MgO": "26.6", "MnO": "0.3",
        "K2O": "0.1", "Na2O": "0.9", "FeS": "6.1", "H2O+C": "1.1",
    }
    assert sum(
        (Decimal(value) for value in initial_start["values"]["composition_wt_pct"].values()),
        Decimal("0"),
    ) == Decimal("100.0")
    for row in source_rows:
        sample = row["values"]["starting_composition_id"]
        assert sample in {"sample-A", "sample-B"}
        assert row["values"]["composition_id"] == START_SAMPLE_ID
        assert row["values"]["field_locators"]["composition_id"]["line_range"] == "16"
        assert row["starting_composition_observation_id"] == start["observation_id"]
        locator = row["locator"]
        assert locator["quotes_path"].endswith("/t2.csv")
        assert locator["line_range"]

    warnings = []
    errors = validator.validate_extract_document(
        document,
        expected_source_id="shimaoka-nakamura-1989-nipr2-252",
        pre_policy_ids=set(),
        check_fidelity_match=True,
        fidelity_warnings=warnings,
        artifact_root=ROOT,
    )
    assert not errors
    assert not [warning for warning in warnings if warning.kind == "uncovered_observation"]

    mutated = deepcopy(document)
    mutated["species"]["Na"]["observations"][0]["values"]["residue_ppm"] = 999
    assert any(
        "value mismatch" in error
        for error in validator.check_all_fidelity_samples_match(mutated, label="mutated Shimaoka Na cell")
    )
    mutated_start = deepcopy(document)
    initial_start = next(
        row for row in mutated_start["species"]["Na"]["context"]
        if row["observation_id"] == START_ID
    )
    initial_start["values"]["composition_wt_pct"]["H2O+C"] = "999"
    assert any(
        "value mismatch" in error
        for error in validator.check_all_fidelity_samples_match(
            mutated_start, label="mutated Shimaoka starting oxide cell"
        )
    )
    assert not migrator.result.validation.hard_issues
