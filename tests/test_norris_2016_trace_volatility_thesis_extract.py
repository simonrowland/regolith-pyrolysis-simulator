"""Norris (2016) printed EBT1 starting composition migration pins."""

from decimal import Decimal
from pathlib import Path

import yaml

from simulator.accounting.formulas import ATOMIC_WEIGHTS_G_PER_MOL, parse_formula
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


def test_table_5_2_printed_silver_oxide_recomputes_to_elemental_ppm() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    silver_cells = [
        observation["values"]["initial_concentration"]
        for block in document["species"].values()
        for observation in block.get("observations", [])
        if (
            observation.get("values", {})
            .get("initial_concentration", {})
            .get("oxide_as_published")
            == "Ag2O"
        )
    ]
    assert len(silver_cells) == 4

    for cell in silver_cells:
        assert cell["value_as_published"] == "353"
        assert cell["units_as_published"] == "µg.g−1"
        assert cell["sigma_as_published"] == "11"
        assert cell["locator"]["table"] == "5.2"
        assert cell["locator"]["row"] == "Ag2O"

        oxide = parse_formula(cell["oxide_as_published"])
        silver_atoms = Decimal(str(oxide.elements["Ag"]))
        oxide_molar_mass = sum(
            Decimal(str(ATOMIC_WEIGHTS_G_PER_MOL[element])) * Decimal(str(count))
            for element, count in oxide.elements.items()
        )
        silver_molar_mass = Decimal(str(ATOMIC_WEIGHTS_G_PER_MOL["Ag"]))
        # µg/g elemental = µg/g oxide × n × M(element) / M(oxide); n and
        # molar masses come from the parsed formula and repository weight table.
        elemental_ppm = (
            Decimal(cell["value_as_published"])
            * silver_atoms
            * silver_molar_mass
            / oxide_molar_mass
        )
        assert elemental_ppm.quantize(Decimal("0.01")) == Decimal("328.63")
