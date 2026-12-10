"""Starting trace-element ppm conditions for the Gibson-Hubbard series."""

from decimal import Decimal
from pathlib import Path

import yaml

from simulator.battery.migrate import Migrator


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/kems-024-gibson-hubbard-1972.yaml"
SOURCE_SHA256 = "4b63f804aee31466aefdbfc02dbadd136adb4c94db5bb2026bc75a0872974102"


def test_table_2_initial_trace_ppm_reaches_all_14163_residue_points() -> None:
    document = yaml.safe_load(EXTRACT.read_text())
    expected = {"K": "4840", "Na": "5100"}
    for formula, value in expected.items():
        series = next(
            item
            for item in document["species"][formula]["observations"]
            if item["observation_id"].endswith("14163_1050c_residue_series")
        )
        points = series["values"]["series"]
        assert len(points) == 4
        assert all(
            point["point_conditions"]["starting_component_ppm"]["state"]["value"]
            == value
            for point in points
        )
        assert all(
            point["point_conditions"]["starting_component_ppm"]["locator"][
                "source_sha256"
            ]
            == SOURCE_SHA256
            for point in points
        )

    migrator = Migrator(root=ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    observations = [
        observation
        for observation in migrator.result.observations.values()
        if "_14163_1050c_residue_series::" in observation.observation_id
    ]
    assert len(observations) == 8
    for observation in observations:
        formula = observation.identity.species.formula
        assert formula in expected
        assert observation.identity.temperature_K is not None
        assert observation.identity.temperature_K.is_value
        assert observation.identity.temperature_K.value == Decimal("1323.15")
        starting = observation.point_conditions["starting_component_ppm"]
        assert starting.state.is_value
        assert starting.state.value == Decimal(expected[formula])
        assert starting.locator.page == 3
        assert starting.locator.published_page == 2005
        assert starting.locator.pdf_page_index == 2
        assert starting.locator.table == "2"
    assert not migrator.result.validation.hard_issues
