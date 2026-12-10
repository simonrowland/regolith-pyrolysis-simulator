"""Norris (2016) printed EBT1 starting composition migration pins."""

from pathlib import Path

import yaml

from simulator.battery.enums import AmountBasis
from simulator.battery.migrate import Migrator


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/norris-2016-trace-volatility-thesis.yaml"
TABLE_5_2_OXIDES = [
    ["SiO2", "50.66"],
    ["TiO2", "0.96"],
    ["Al2O3", "15.11"],
    ["FeO", "9.69"],
    ["MnO", "0.20"],
    ["MgO", "8.90"],
    ["CaO", "12.28"],
    ["Na2O", "1.96"],
    ["K2O", "0.07"],
]


def test_table_5_2_starting_oxides_reach_every_migrated_observation() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    source_experiments = document["experiments"]
    assert len(source_experiments) == 4
    for experiment in source_experiments:
        initial = experiment["sample"]["initial_composition"]
        assert initial["state"]["value"]["components"] == TABLE_5_2_OXIDES
        assert initial["state"]["value"]["amount_basis"] == "mass_percent"
        assert initial["locator"] == {
            "page": 220,
            "pdf_page_index": 219,
            "published_page": 190,
            "table": "5.2",
            "record": "EBT1",
        }

    migrator = Migrator(root=ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    result = migrator.result
    assert len(result.observations) >= 64
    assert len(result.experiments) == 4

    for observation in result.observations.values():
        experiment = result.experiments[observation.experiment_id]
        initial = experiment.sample.initial_composition
        assert initial is not None and initial.state.is_value
        composition = initial.state.value
        assert composition.amount_basis is AmountBasis.MOLE_FRACTION
        assert {name for name, _amount in composition.components} == {
            formula for formula, _amount in TABLE_5_2_OXIDES
        }
        assert initial.locator is not None
        assert initial.locator.published_page == 190
        assert initial.locator.table == "5.2"
        assert initial.locator.record == "EBT1"
