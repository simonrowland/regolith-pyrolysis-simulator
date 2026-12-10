"""Migration pins for Renggli et al. (2022), Table 1."""

from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import yaml

from simulator.battery.enums import Quantity
from simulator.battery.migrate import Migrator

ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/renggli-2022-te-evaporation.yaml"


def test_table1_residue_concentrations_and_conditions_migrate() -> None:
    extract = yaml.safe_load(EXTRACT.read_text())
    source_values = next(
        row["values"]
        for row in extract["species"]["Te"]["observations"]
        if row["observation_id"] == "renggli_2022_table1_residue_te"
    )
    source_series = source_values["series"]
    starting_assays = next(
        row["values"]["starting_material_assays"]
        for row in extract["species"]["Te"]["context"]
        if row["observation_id"] == "renggli_2022_table1_all_printed_cells"
    )
    initial_mean = starting_assays["initial_mean"]
    db02 = starting_assays["DB02"]
    printed_table = next(
        row["values"]["table_as_printed"]
        for row in extract["species"]["Te"]["context"]
        if row["observation_id"] == "renggli_2022_table1_all_printed_cells"
    )
    initial_ppm = Decimal(initial_mean["measured_ppm"])
    assert initial_ppm == Decimal("6839")
    assert initial_mean["two_sigma_ppm"] == "1041"
    assert initial_mean["locator"]["record"] == "Initial mean (±2s.d.)"
    assert initial_mean["locator"]["source_sha256"] == (
        "b15a8cf51e77c30e53474c4f888623547bd591aa177b555f4141969f6ef52e95"
    )
    assert db02["measured_ppm"] == "7589"
    assert db02["two_sigma_ppm"] == "139"
    assert db02["locator"]["record"] == "DB02 Glass powder"
    for source_row in source_series:
        starting = source_row["point_conditions"]["starting_component_ppm"]
        assert Decimal(starting["state"]["value"]) == initial_ppm
        assert starting["locator"] == initial_mean["locator"]
    assert (
        Decimal("5874") / initial_ppm
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == Decimal("0.86")
    assert (
        Decimal("7661") / initial_ppm
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == Decimal("1.12")
    assert "0.86 ± 0.13" in printed_table
    assert "1.12 ± 0.17" in printed_table

    migrator = Migrator(root=ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()

    observations = tuple(migrator.result.observations.values())
    assert len(observations) == 36
    assert all(o.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION for o in observations)
    for row in observations:
        starting = row.point_conditions["starting_component_ppm"]
        assert starting.state.value == initial_ppm
        assert starting.locator is not None
        assert starting.locator.record == "Initial mean (±2s.d.)"
    db05 = [o for o in observations if "row=DB05" in o.locator.note]
    assert len(db05) == 1
    observation = db05[0]
    assert observation.value.point == Decimal("5874")
    assert observation.identity.temperature_K.value == Decimal("1141.15")
    assert observation.point_conditions["log_fO2_nominal"].state.value == Decimal("-0.68")
    assert observation.locator.published_page == 40
    assert not migrator.result.validation.hard_issues


def test_all_figure_records_are_deferred_with_identity() -> None:
    extract = yaml.safe_load(EXTRACT.read_text())
    figures = [
        row for row in extract["species"]["Te"]["context"]
        if row.get("type") == "figure_only"
    ]
    assert len(figures) == 5
    assert all(row["values"]["digitisation"] == "deferred to a figure pass" for row in figures)
    assert all(row["values"]["identity"]["temperature_as_printed"] for row in figures)
    assert all(row["values"]["panel_series_marker_counts"] for row in figures)
