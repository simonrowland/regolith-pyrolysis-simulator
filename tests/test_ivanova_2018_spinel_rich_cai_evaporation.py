from decimal import Decimal
from pathlib import Path

import yaml

from simulator.battery.enums import AdmissionStatus, Quantity, ValueKind
from tests.battery.factories import migrate_one_extract


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/ivanova-2018-spinel-rich-cai-evaporation.yaml"
STARTING_OXIDES = {
    "MgO": Decimal("16.02"),
    "Al2O3": Decimal("37.72"),
    "SiO2": Decimal("33.71"),
    "CaO": Decimal("12.56"),
}


def test_ivanova_2018_residue_series_migrates_and_pins_table_1_values():
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    source_row = document["species"]["CaO"]["observations"][0]["values"]["series"][0]
    source_locator = source_row["point_conditions"]["starting_composition"]["locator"]
    assert source_locator["source_sha256"] == (
        "8a0f1ed3c4073a5d4e28813a4abf40136be29cba7a8dc6c7fe5e7d2ad763ca4f"
    )
    assert source_locator["record"] == "5aN-3"
    migrator = migrate_one_extract(
        ROOT,
        EXTRACT,
        index={document["source_id"]: dict(document["source"])},
        aliases={},
    )
    migrator.finalize()

    assert migrator.result.validation is not None
    assert migrator.result.validation.ok
    assert migrator.result.validation.hard_issues == ()
    assert len(migrator.result.observations) == 32
    for observation in migrator.result.observations.values():
        assert observation.identity.quantity.is_value
        assert (
            observation.identity.quantity.value
            is Quantity.RESIDUE_COMPONENT_COMPOSITION
        )
        assert observation.value.kind is ValueKind.POINT
        assert observation.admission.status is AdmissionStatus.ADMITTED
        assert observation.identity.temperature_K.is_value
        assert observation.identity.temperature_K.value == Decimal("2173.15")
        assert observation.point_conditions is not None
        temperature = observation.point_conditions["temperature_K"]
        assert temperature.state.is_value
        assert temperature.state.value == Decimal("2173.15")
        assert temperature.locator is not None
        printed_composition = observation.point_conditions["printed_composition"]
        assert printed_composition.state.is_value
        assert printed_composition.locator is not None
        starting = observation.point_conditions["starting_composition"]
        assert starting.state.is_value
        assert starting.state.value == STARTING_OXIDES
        assert starting.locator is not None
        assert starting.locator.page == 1
        assert starting.locator.table == "1"
        assert starting.locator.record == "5aN-3"
        elapsed = observation.point_conditions["time_min"]
        assert elapsed.state.is_value
        assert elapsed.locator is not None
    series = document["species"]["CaO"]["observations"][0]["values"]["series"]
    oxides = ("SiO2", "Al2O3", "MgO", "CaO")
    rows_by_composition = {
        tuple(
            (oxide, Decimal(str(row[f"{oxide}_wt_pct"])))
            for oxide in oxides
        ): row
        for row in series
    }
    for observation in migrator.result.observations.values():
        printed = observation.point_conditions["printed_composition"].state.value
        composition_key = tuple(
            (oxide, Decimal(str(printed[oxide]))) for oxide in oxides
        )
        source_row = rows_by_composition[composition_key]
        formula = observation.identity.species.formula
        assert observation.value.point == Decimal(
            str(source_row[f"{formula}_wt_pct"])
        )

    migrated_pins = {
        ("SiO2", Decimal("33.71")),
        ("MgO", Decimal("16.02")),
        ("SiO2", Decimal("13.95")),
        ("CaO", Decimal("23.29")),
    }
    assert migrated_pins <= {
        (observation.identity.species.formula, observation.value.point)
        for observation in migrator.result.observations.values()
    }
    first = next(row for row in series if row["sample"] == "5aN-3")
    later = next(row for row in series if row["sample"] == "5aN-2")
    assert first["MgO_wt_pct"] == 16.02
    assert later["SiO2_wt_pct"] == 13.95


def test_ivanova_scalar_printed_composition_is_preserved_and_not_converted():
    from simulator.battery.migrate import _owner_initial_from_printed

    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    experiment_id = document["experiments"][0]["experiment_id"]
    migrator = migrate_one_extract(
        ROOT,
        EXTRACT,
        index={document["source_id"]: dict(document["source"])},
        aliases={},
    )
    migrator.finalize()

    experiment = next(
        experiment
        for experiment in migrator.result.experiments.values()
        if experiment.experiment_id.endswith(f"::experiment::{experiment_id}")
    )
    printed = experiment.sample.printed_composition
    assert printed is not None and printed.state.is_value
    assert printed.state.value == (
        "CAI 5aN-like composition; target CaO/Al2O3 ratio ~0.3"
    )

    refused_initial = _owner_initial_from_printed(printed)
    assert refused_initial is not None
    assert refused_initial.state.is_unknown
