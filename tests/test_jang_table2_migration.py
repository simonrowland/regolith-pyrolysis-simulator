from collections import Counter
from decimal import Decimal, InvalidOperation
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
EXTRACT = REPO_ROOT / "data/literature/extracts" / f"{SOURCE_ID}.yaml"
OXIDES = ("CaO", "SiO2", "MgO", "Al2O3", "FeO")
REPEATED_EXPERIMENTS = (
    "362",
    "92",
    "385",
    "439",
    "430",
    "121",
    "160",
    "217",
    "375",
    "435",
)
PAGE_4_TABLE_1_EXPERIMENTS = {
    "210",
    "238",
    "239",
    "554",
    "395",
    "460",
    "462",
    "54",
    "370",
    "428",
    "553",
}


def test_jang_table_printings_and_phase_rows_migrate_with_conditions():
    doc = load_yaml(EXTRACT)
    assert isinstance(doc, dict)
    source_rows = [row for _formula, row in iter_extract_observations(doc)]
    assert len(source_rows) == 378
    assert Counter(str(row["locator"]["table"]) for row in source_rows) == {
        "1": 201,
        "2": 177,
    }
    assert Counter(row["phase"] for row in source_rows) == {"l": 213, "cr": 165}

    table_segments = {
        (
            row["locator"]["page"],
            str(row["locator"]["table"]),
            str(row["values"]["experiment_no_as_printed"]),
        )
        for row in source_rows
    }
    assert PAGE_4_TABLE_1_EXPERIMENTS <= {
        experiment
        for page, table, experiment in table_segments
        if page == 4 and table == "1"
    }
    assert Counter((page, table) for page, table, _experiment in table_segments) == {
        (3, "1"): 73,
        (4, "1"): 39,
        (4, "2"): 15,
        (5, "2"): 67,
        (6, "2"): 20,
    }
    experiments_by_table = {
        table: {
            experiment
            for _page, row_table, experiment in table_segments
            if row_table == table
        }
        for table in ("1", "2")
    }
    assert {table: len(numbers) for table, numbers in experiments_by_table.items()} == {
        "1": 111,
        "2": 102,
    }
    assert len(experiments_by_table["1"] | experiments_by_table["2"]) == 203
    assert experiments_by_table["1"] & experiments_by_table["2"] == set(
        REPEATED_EXPERIMENTS
    )
    assert not any(
        row["locator"]["page"] == 5
        and str(row["locator"]["table"]) == "1"
        and str(row["values"]["experiment_no_as_printed"]) == "140"
        for row in source_rows
    )
    assert sum(
        row["locator"]["page"] == 5
        and str(row["locator"]["table"]) == "2"
        and str(row["values"]["experiment_no_as_printed"]) == "140"
        for row in source_rows
    ) == 2

    for row in source_rows:
        values = row["values"]
        assert row["regime"] == "quench_equilibration"
        assert values["starting_composition_status"]["status"] == "unstated"
        assert "phase_compositions" not in values
        assert values["basis"] == "wt_percent"
        assert tuple(values["composition_mass_percent"]) == OXIDES
        assert len(values["rows"]) == len(OXIDES)
        assert {
            cell["analyte"]: str(cell["value"]) for cell in values["rows"]
        } == {
            oxide: str(values["composition_mass_percent"][oxide])
            for oxide in OXIDES
        }
        if row["phase"] == "l":
            assert values["phase_label"] == "melt"
        else:
            assert row["phase"] == "cr"
            assert "phase_label" not in values

    migrator = Migrator(root=REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    assert len(migrator.result.observations) == 1065
    migrated_by_parent = {}
    for observation in migrator.result.observations.values():
        parent = observation.observation_id.split("::rows:", 1)[0].rsplit("::", 1)[-1]
        migrated_by_parent.setdefault(parent, []).append(observation)

    source_experiments = {
        experiment["experiment_id"]: experiment for experiment in doc["experiments"]
    }
    migrated_experiments = {
        experiment.experiment_id.rsplit("::", 1)[-1]: experiment
        for experiment in migrator.result.experiments.values()
    }
    solids = [row for row in source_rows if row["phase"] == "cr"]
    solid_refusals = [
        entry
        for entry in migrator.result.queue
        if "phase_label is not a closed phase role" in entry.why
    ]
    assert len(solid_refusals) == len(solids) == 165

    for row in source_rows:
        values = row["values"]
        observation_id = row["observation_id"]
        source_experiment = source_experiments[row["experiment"]]
        experiment = migrated_experiments[row["experiment"]]
        temperature = select_declared_source(
            AXIS_TEMPERATURE_K, None, values
        )
        assert temperature.available and temperature.amount is not None
        migrated_children = migrated_by_parent.get(observation_id, [])
        if row["phase"] == "l":
            assert len(migrated_children) == len(OXIDES)
            actual = {
                child.identity.species.formula: child.value.point
                for child in migrated_children
            }
            assert actual == {
                oxide: Decimal(str(values["composition_mass_percent"][oxide]))
                for oxide in OXIDES
            }
        else:
            assert any(
                entry.observation_id.endswith(f"::{observation_id}")
                for entry in solid_refusals
            )
        for child in migrated_children:
            assert child.experiment_id == experiment.experiment_id
            assert child.identity.temperature_K.is_value
            assert child.identity.temperature_K.value == temperature.amount
            if values["experiment_no_as_printed"] == "362":
                assert child.identity.temperature_K.value == Decimal("1653")
        for key, condition in source_experiment["conditions"].items():
            if not isinstance(condition, dict) or "locator" not in condition:
                continue
            migrated_condition = experiment.conditions[key]
            assert migrated_condition.locator is not None
            assert migrated_condition.locator.page == condition["locator"].get(
                "page"
            )
            assert migrated_condition.locator.table == condition["locator"].get(
                "table"
            )
            source_state = condition["state"]
            if source_state["tag"] == "value":
                try:
                    expected = Decimal(str(source_state["value"]).replace(" ", ""))
                except InvalidOperation:
                    assert migrated_condition.state.is_unknown
                    assert migrated_condition.state.reason == (
                        f"condition {key} is not a scalar numeric value"
                    )
                else:
                    assert migrated_condition.state.is_value
                    assert migrated_condition.state.value == expected
            else:
                assert migrated_condition.state.is_unknown
                assert migrated_condition.state.reason == source_state["reason"]
            if key.startswith("nominal_"):
                assert migrated_condition.state.is_value
                assert migrated_condition.state.value == Decimal(
                    str(source_state["value"])
                )
