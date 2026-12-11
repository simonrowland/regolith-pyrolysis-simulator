"""Migration pins for Mendybaev et al. (2013), Table 1 residue analyses."""

from decimal import Decimal
from pathlib import Path

import yaml

from simulator.battery.enums import Quantity, ValueKind
from simulator.battery.migrate import Migrator


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/mendybaev-2013-fun-cai-evaporation.yaml"
SOURCE_SHA256 = "10505b3802f450eecf478d238c44a537000f676a9b14c2867825a889dfdc8c46"
TABLE1_INITIAL_MASS_KG = {
    "FUN1-3": Decimal("0.0000161"),
    "FUN1-12": Decimal("0.0000214"),
    "FUN1-15": Decimal("0.0000258"),
    "FUN1-13": Decimal("0.0000286"),
    "FUN1-1": Decimal("0.0000103"),
    "FUN1-10": Decimal("0.0000214"),
    "FUN1-5": Decimal("0.0000180"),
    "FUN1-11": Decimal("0.0000300"),
    "FUN1-16": Decimal("0.0000238"),
    "FUN1-4": Decimal("0.0000278"),
    "FUN1-14": Decimal("0.0000290"),
    "FUN1-9": Decimal("0.0000377"),
    "FUN1-17": Decimal("0.0000278"),
    "FUN1-18": Decimal("0.0000312"),
    "FUN2-4": Decimal("0.0000334"),
    "FUN2-5": Decimal("0.0000315"),
    "FUN2-1": Decimal("0.0000619"),
    "FUN2-2": Decimal("0.0000455"),
    "FUN2-3": Decimal("0.0000372"),
    "FUN2-8": Decimal("0.0000309"),
    "FUN2-7": Decimal("0.0000418"),
    "FUN2-6": Decimal("0.0000419"),
    "FUN2-9": Decimal("0.0000559"),
    "FUN2-10": Decimal("0.0000514"),
}


def test_table_1_fun1_3_residue_composition_and_conditions_migrate() -> None:
    migrator = Migrator(root=ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()

    row = [
        observation
        for observation in migrator.result.observations.values()
        if observation.locator.note == "row=FUN1-3"
    ]
    assert len(row) == 4
    assert all(o.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION for o in row)
    assert {o.identity.species.formula: o.value.point for o in row} == {
        "MgO": Decimal("50.01"),
        "Al2O3": Decimal("4.04"),
        "SiO2": Decimal("42.99"),
        "CaO": Decimal("2.96"),
    }
    assert all(o.identity.temperature_K.value == Decimal("2173.15") for o in row)
    assert all(
        o.point_conditions["total_pressure_Pa"].state.value.bound_value
        == Decimal("0.0001")
        for o in row
    )
    assert all(o.point_conditions["time_min"].state.value == Decimal("0") for o in row)
    assert not migrator.result.validation.hard_issues


def test_table_1_initial_weights_migrate_to_each_residue_row() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    pin = document["fidelity_samples"][0]
    assert pin["value"] == "50.01"
    assert pin["locator"]["source_sha256"] == SOURCE_SHA256
    assert pin["locator"]["row"] == "FUN1-3"
    assert pin["locator"]["column"] == "MgO, wt%"

    source_masses = []
    for container in document["species"].values():
        for raw in container.get("observations") or ():
            for point in raw["values"].get("series") or ():
                sample = point["sample"]
                mass = point["point_conditions"]["sample_mass_kg"]
                assert sample in TABLE1_INITIAL_MASS_KG
                assert Decimal(mass["state"]["value"]) == TABLE1_INITIAL_MASS_KG[sample]
                locator = mass["locator"]
                assert locator["source_sha256"] == SOURCE_SHA256
                assert locator["page"] == 5
                assert locator["pdf_page_index"] == 4
                assert locator["published_page"] == 372
                assert locator["table"] == "1"
                assert locator["row"] == sample
                assert locator["column"] == "Initial weight, g"
                source_masses.append(sample)
    assert len(source_masses) == 96
    assert set(source_masses) == set(TABLE1_INITIAL_MASS_KG)
    assert all(source_masses.count(sample) == 4 for sample in TABLE1_INITIAL_MASS_KG)

    migrator = Migrator(root=ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    observations = tuple(migrator.result.observations.values())
    assert len(observations) == 96
    for observation in observations:
        sample = observation.locator.note.removeprefix("row=")
        mass = observation.point_conditions["sample_mass_kg"]
        assert mass.state.is_value
        assert mass.state.value == TABLE1_INITIAL_MASS_KG[sample]
        assert mass.locator is not None


def test_bounded_identity_conditions_stay_on_mendybaev_points(tmp_path: Path) -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    mass_override = {
        "state": {
            "tag": "value",
            "value": {
                "kind": "bound",
                "bound_operator": "<=",
                "bound_value": "0.0001",
            },
        },
        "locator": {"table": "1", "row": "FUN1-3"},
    }
    overridden = 0
    for container in document["species"].values():
        for observation in container.get("observations") or ():
            for point in observation["values"].get("series") or ():
                if point.get("sample") == "FUN1-3":
                    point["point_conditions"]["sample_mass_kg"] = mass_override
                    overridden += 1
    assert overridden == 4
    extract = tmp_path / EXTRACT.name
    extract.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")

    migrator = Migrator(root=ROOT, index={}, aliases={})
    migrator._migrate_extract(extract)
    migrator.finalize()

    observations = tuple(migrator.result.observations.values())
    row_points = [
        observation
        for observation in observations
        if observation.locator.note == "row=FUN1-3"
    ]
    assert len(observations) == 96
    assert len(row_points) == 4
    for observation in row_points:
        pressure = observation.point_conditions["total_pressure_Pa"]
        mass = observation.point_conditions["sample_mass_kg"]
        assert pressure.state.is_value
        assert pressure.state.value.kind is ValueKind.BOUND
        assert pressure.state.value.bound_operator == "<"
        assert observation.identity.total_pressure_Pa.is_unknown
        assert mass.state.is_value
        assert mass.state.value.kind is ValueKind.BOUND
        assert mass.state.value.bound_operator == "<="
        assert observation.identity.sample_mass_kg.is_unknown


def test_table_1_fun2_residues_migrate_to_the_fun2_experiment() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    migrator = Migrator(root=ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()

    observations = tuple(migrator.result.observations.values())
    fun1 = [o for o in observations if o.locator.note and o.locator.note.startswith("row=FUN1-")]
    fun2 = [o for o in observations if o.locator.note and o.locator.note.startswith("row=FUN2-")]
    assert len(fun1) == 56
    assert len(fun2) == 40
    assert all(o.experiment_id.endswith("mendybaev-fun1-vacuum-evaporation") for o in fun1)
    assert all(o.experiment_id.endswith("mendybaev-fun2-vacuum-evaporation") for o in fun2)

    expected_starts = {
        "FUN1": {
            "MgO": "53.14",
            "Al2O3": "2.97",
            "SiO2": "41.27",
            "CaO": "2.36",
        },
        "FUN2": {
            "MgO": "33.03",
            "Al2O3": "15.18",
            "SiO2": "38.39",
            "CaO": "13.40",
        },
    }
    for experiment in document["experiments"]:
        family = "FUN1" if "fun1" in experiment["experiment_id"] else "FUN2"
        start = experiment["sample"]["printed_composition"]
        assert start["state"]["value"] == expected_starts[family]
        assert start["locator"]["table"] == "1"
        assert start["locator"]["row"] == f"{family} starting"
    for observation in (*fun1, *fun2):
        family = "FUN1" if observation.locator.note.startswith("row=FUN1-") else "FUN2"
        starting = observation.point_conditions["starting_composition"]
        assert starting.state.is_value
        assert starting.state.value == expected_starts[family]
        assert starting.locator.page == 5
        assert starting.locator.published_page == 372
        assert starting.locator.table == "1"
    fun2_10_mgo = [
        o for o in fun2
        if o.locator.note == "row=FUN2-10"
        and o.identity.species.formula == "MgO"
    ]
    assert len(fun2_10_mgo) == 1
    assert fun2_10_mgo[0].value.point == Decimal("1.55")
    assert sum(o.experiment_id == fun2_10_mgo[0].experiment_id for o in observations) == 40
    assert not migrator.result.validation.hard_issues


def test_table_1_residue_uncertainties_migrate_from_each_printed_sigma(
    tmp_path: Path,
) -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    series = next(
        observation["values"]["series"]
        for observation in document["species"]["SiO2"]["observations"]
        if observation["observation_id"]
        == "mendybaev_2013_table1_fun1_residue_composition_series"
    )
    fun1_mgo = next(row for row in series if row["run_id"] == "FUN1-3")
    fun2_series = next(
        observation["values"]["series"]
        for species in document["species"].values()
        for observation in species["observations"]
        if observation.get("observation_id")
        == "mendybaev_2013_table1_fun2_residue_composition_series"
    )
    fun2_cao = next(
        row
        for row in fun2_series
        if row["run_id"] == "FUN2-10" and "CaO_wt_pct" in row
    )

    def migrated(path: Path):
        migrator = Migrator(root=ROOT, index={}, aliases={})
        migrator._migrate_extract(path)
        migrator.finalize()
        assert len(migrator.result.observations) == 96
        assert not migrator.result.validation.hard_issues
        for observation in migrator.result.observations.values():
            assert observation.identity.temperature_K.value == Decimal("2173.15")
            elapsed = observation.point_conditions["time_min"]
            assert elapsed.state.is_value
            assert elapsed.locator is not None
        return migrator

    def residue_uncertainty(
        migrator: Migrator, row: str, formula: str
    ) -> tuple[str, str | None]:
        observation = next(
            item
            for item in migrator.result.observations.values()
            if item.locator.note == f"row={row}"
            and item.identity.species.formula == formula
        )
        assert observation.uncertainty.kind.value == "printed"
        return (
            observation.uncertainty.verbatim["sigma"],
            observation.uncertainty.verbatim.get("confidence_level"),
        )

    original = migrated(EXTRACT)
    assert residue_uncertainty(original, "FUN1-3", "MgO") == (
        "0.31",
        "not_stated",
    )
    assert residue_uncertainty(original, "FUN2-10", "CaO") == (
        "0.10",
        "not_stated",
    )

    fun1_mgo["sigma"] = "0.99"
    fun2_cao["sigma"] = "0.77"
    fun1_observation = next(
        observation
        for observation in document["species"]["SiO2"]["observations"]
        if observation["observation_id"]
        == "mendybaev_2013_table1_fun1_residue_composition_series"
    )
    fun1_observation["uncertainty"]["confidence_level"] = "one_sigma"
    mutated_extract = tmp_path / EXTRACT.name
    mutated_extract.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    mutated = migrated(mutated_extract)
    assert residue_uncertainty(mutated, "FUN1-3", "MgO") == (
        "0.99",
        "one_sigma",
    )
    assert residue_uncertainty(mutated, "FUN2-10", "CaO") == (
        "0.77",
        "not_stated",
    )


def test_all_deferred_figure_records_have_separate_captions() -> None:
    extract = yaml.safe_load(EXTRACT.read_text())
    figures = [
        row for row in extract["species"]["SiO2"]["context"]
        if row.get("type") == "figure_only"
    ]
    assert len(figures) == 12
    figure7 = next(row for row in figures if row["locator"]["figure"] == "7")
    figure8 = next(row for row in figures if row["locator"]["figure"] == "8")
    assert "Fig. 8." not in figure7["values"]["caption_as_printed"]
    assert "as a function of the amount of 24Mg remaining" in figure7["values"]["caption_as_printed"]
    assert "Fig. 7." not in figure8["values"]["caption_as_printed"]
    assert "Same as Fig. 7 but for 29Si/28Si" in figure8["values"]["caption_as_printed"]
    for number in (1, 3, 10, 11, 12):
        figure = next(row for row in figures if row["locator"]["figure"] == str(number))
        assert figure["values"]["caption_as_printed"].startswith(f"Fig. {number}.")
    assert all(row["values"]["digitisation"] == "deferred to a figure pass" for row in figures)


def test_unique_l4b_context_values_are_retained_with_source_locators() -> None:
    extract = yaml.safe_load(EXTRACT.read_text())
    contexts = {
        row["observation_id"]: row
        for section in extract["species"].values()
        for row in section.get("context", [])
    }

    factor = contexts["mendybaev_2013_abstract_unique_isotope_factor_context"]
    assert factor["values"]["value"] == "0.98372 ± 0.00041"
    assert factor["locator"]["page"] == 1
    assert factor["locator"]["published_page"] == 368

    rate_estimates = contexts["mendybaev_2013_printed_evaporation_rate_estimates_context"]
    assert len(rate_estimates["values"]["estimates_as_printed"]) == 5
    natural_estimates = contexts["mendybaev_2013_natural_cai_isotope_loss_estimates_context"]
    assert len(natural_estimates["values"]["estimates_as_printed"]) == 2
    for row in rate_estimates["values"]["estimates_as_printed"]:
        assert row["locator"]["page"] == 15
        assert row["locator"]["published_page"] == 382
    for row in natural_estimates["values"]["estimates_as_printed"]:
        assert "page" in row["locator"]
        assert "published_page" in row["locator"]
