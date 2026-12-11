"""Source fidelity and migration pins for Richter et al. (2002), Table 1."""

from copy import deepcopy
from decimal import Decimal
from pathlib import Path

from simulator.battery.enums import Quantity
from tests.battery.factories import migrate_one_extract
from tools import validate_literature_extracts as validator


ROOT = Path(__file__).resolve().parents[1]
SID = "kems-037-richter-2002"
EXTRACT = ROOT / "data/literature/extracts" / f"{SID}.yaml"
STARTS = {
    "B-133-0": {
        "MgO": "11.94", "SiO2": "46.04", "CaO": "22.64", "Al2O3": "19.30",
    },
    "B-113-0": {
        "MgO": "12.67", "SiO2": "47.89", "CaO": "19.66", "Al2O3": "19.78",
    },
    "BCAI-0": {
        "MgO": "17.84", "SiO2": "37.04", "CaO": "24.61", "Al2O3": "20.51",
    },
}
SAMPLES = {
    "B-133-0": {"B-133-11", "B-133-12", "B-133-13", "B-133-15", "B-133-16", "B-133-17", "B-133-19"},
    "B-113-0": {"B-113-3", "B-113-4", "B-113-8", "B-113-9", "B-113-10"},
    "BCAI-0": {"BCAI-ss1", "BCAI-ss2", "BCAI-s1", "BCAI-s3", "BCAI-m1", "BCAI-m2"},
}


def test_richter_table1_residues_link_to_the_printed_starts_and_conditions() -> None:
    document = validator.load_extract_yaml(EXTRACT)
    observations = document["species"]["Mg"]["observations"]
    assert len(observations) == 3

    points_by_start = {}
    for observation in observations:
        start_id = observation["values"]["composition_id"]
        assert start_id in STARTS
        values = observation["values"]
        assert values["quantity"] == "residue_composition_vs_time"
        assert values["composition_wt_pct"] == STARTS[start_id]
        assert values["starting_Mg_loss_pct_as_published"] == "≡0.00"
        assert set(values["field_locators"]) == {
            *(f"composition_wt_pct.{oxide}" for oxide in STARTS[start_id]),
            "starting_Mg_loss_pct_as_published",
        }
        assert values["apparatus_as_published"].startswith("Langmuir free-evaporation")
        assert observation["locator"]["quotes_path"].endswith("/table1.csv")
        assert observation["locator"]["line_range"]
        assert all(
            observation["locator"][key]
            for key in ("page", "published_page", "table", "row", "column", "source_sha256")
        )

        points = values["series"]
        assert {point["sample_id"] for point in points} == SAMPLES[start_id]
        assert len(points) == len(SAMPLES[start_id])
        points_by_start[start_id] = points
        for point in points:
            assert point["T_C"]
            assert point["t_min"]
            assert point["mass_loss_pct"]["state"]["tag"] == "unknown"
            assert "not total sample mass loss" in point["mass_loss_pct"]["state"]["reason"]
            assert point["point_conditions"]["temperature_C"]["state"]["tag"] == "value"
            assert point["point_conditions"]["temperature_C"]["locator"]["line_range"]
            assert point["point_conditions"]["duration_min"]["state"]["tag"] == "value"
            assert point["point_conditions"]["duration_min"]["locator"]["line_range"]
            assert point["point_conditions"]["atmosphere"]["state"]["tag"] == "value"
            assert point["locator"]["quotes_path"].endswith("/table1.csv")
            assert point["locator"]["line_range"]
            assert set(point["field_locators"]) == {
                "sample_id", "T_C", "t_min", "MgO_wt_pct", "SiO2_wt_pct",
                "CaO_wt_pct", "Al2O3_wt_pct", "Mg_loss_pct_as_published",
            }
            assert all(
                locator["page"] and locator["table"] and locator["row"]
                and locator["column"] and locator["line_range"] and locator["source_sha256"]
                for locator in point["field_locators"].values()
            )

    all_points = [point for points in points_by_start.values() for point in points]
    assert len(all_points) == 18
    gas_mixture_rows = {"B-113-3", "B-113-4"}
    assert {
        point["sample_id"]
        for point in all_points
        if point["point_conditions"]["atmosphere"]["state"]["value"] == "H2 + CO2"
    } == gas_mixture_rows
    for point in all_points:
        pressure = point["point_conditions"]["total_pressure_bar"]
        assert pressure["locator"]["table"] == "1"
        assert pressure["locator"]["row"] == point["sample_id"]
        assert pressure["locator"]["column"] == "pressure_bar"
        if point["sample_id"] in gas_mixture_rows:
            assert pressure["state"]["value"] == "1"
            atmosphere_locator = point["point_conditions"]["atmosphere"]["locator"]
            assert atmosphere_locator["table"] == "1"
            assert atmosphere_locator["row"] == point["sample_id"]
            assert atmosphere_locator["column"] == "atmosphere"
            assert atmosphere_locator["line_range"] == "3"
            assert atmosphere_locator["source_sha256"] == "5cf1659a17c15e827f8cf96eb4db3b2c55825541aa16015ddb23c2cfa194f90b"
        if point["sample_id"].startswith("BCAI-"):
            assert pressure["state"]["value"] == "1.87e-4"
            assert pressure["locator"]["source_sha256"] == "186178b62216a145653b6f85d4f4c1dcab9135ee6d549fd86db1bd7f39525966"
            assert pressure["locator"]["line_range"] == {
                "BCAI-ss1": "17", "BCAI-ss2": "18", "BCAI-s1": "19",
                "BCAI-s3": "20", "BCAI-m1": "21", "BCAI-m2": "22",
            }[point["sample_id"]]
            assert point["point_conditions"]["atmosphere"]["state"]["value"] == "H2"
            atmosphere_locator = point["point_conditions"]["atmosphere"]["locator"]
            assert atmosphere_locator["section"] == "5.3 Analytical Procedures"
            assert atmosphere_locator["source_path"] == (
                "text/kems-037-richter-2002/pdftotext-layout.txt"
            )
            assert atmosphere_locator["quotes_path"] == (
                "text/kems-037-richter-2002/pdftotext-layout.txt"
            )
            assert atmosphere_locator["source_sha256"] == (
                "41b45121fd7534aa72eaa3936ee8e5decf0d87d7de260eb4f12181eb44fbaaf7"
            )
            assert atmosphere_locator["source_pdf_sha256"] == "c64b38eacaa46219824d76d546304aa62e866e989e4260c7188d321e3122d8ae"
            assert atmosphere_locator["line_range"] == "434-435"
    assert sum(isinstance(point["Mg_loss_pct_as_published"], str) for point in all_points) == 15
    assert sum(
        isinstance(point["Mg_loss_pct_as_published"], dict)
        and point["Mg_loss_pct_as_published"]["state"]["tag"] == "unknown"
        for point in all_points
    ) == 3

    assert validator.check_all_fidelity_samples_match(document, label=SID) == []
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
    migrated = [row for row in migrator.result.observations.values() if row.source_id == SID]
    residues = [row for row in migrated if row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION]
    yields = [row for row in migrated if row.identity.quantity.value is Quantity.MASS_LOSS_FRACTION]
    assert len(residues) == 72
    assert not yields
    assert not migrator.result.validation.hard_issues
    for row in residues:
        assert row.identity.temperature_K.is_value
        conditions = row.point_conditions or {}
        assert conditions["temperature_C"].state.is_value
        assert conditions["temperature_C"].locator is not None
        assert conditions["duration_min"].state.is_value
        assert conditions["duration_min"].locator is not None
        assert conditions["atmosphere"].state.is_value
        assert conditions["atmosphere"].locator is not None


def test_richter_mutated_residue_cell_breaks_its_render_checked_pin() -> None:
    document = validator.load_extract_yaml(EXTRACT)
    mutated = deepcopy(document)
    mutated["species"]["Mg"]["observations"][0]["values"]["series"][0]["MgO_wt_pct"] = "999"

    assert any(
        "value mismatch" in error
        for error in validator.check_all_fidelity_samples_match(
            mutated, label="mutated Richter 2002 Table 1 residue cell"
        )
    )
