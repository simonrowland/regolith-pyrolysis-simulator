from decimal import Decimal
from pathlib import Path

from simulator.battery.migrate import (
    AXIS_TEMPERATURE_K,
    Migrator,
    iter_extract_observations,
    load_yaml,
    select_declared_source,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ID = "jang-et-al-2016-cmas-feo-15-20-phase-equilibria"
EXTRACT = (
    REPO_ROOT
    / "data/literature/extracts"
    / f"{SOURCE_ID}.yaml"
)


def test_table_2_page_5_temperature_and_experiment_conditions_migrate():
    doc = load_yaml(EXTRACT)
    assert isinstance(doc, dict)
    rows = [
        row
        for _formula, row in iter_extract_observations(doc)
        if row.get("locator", {}).get("page") == 5
        and str(row.get("locator", {}).get("table")) == "2"
    ]
    assert len(rows) == 29

    migrator = Migrator(root=REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)

    for row in rows:
        observation_id = row["observation_id"]
        migrated = migrator.result.observations[f"{SOURCE_ID}::{observation_id}"]
        temperature = select_declared_source(
            AXIS_TEMPERATURE_K, None, row["values"]
        )
        assert temperature.available and temperature.amount is not None
        assert migrated.identity.temperature_K.is_value
        assert migrated.identity.temperature_K.value == temperature.amount

        experiment = migrator.result.experiments[migrated.experiment_id]
        assert experiment.conditions["nominal_FeO_wt_percent"].state.value == Decimal(
            "20"
        )
        assert experiment.conditions["nominal_FeO_wt_percent"].locator is not None
        assert experiment.conditions["nominal_CaO_SiO2_ratio"].state.value == Decimal(
            "1.3"
        )
        assert experiment.conditions["nominal_CaO_SiO2_ratio"].locator is not None
