"""Render pins and isolated migration checks for the Floss et al. extract."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import yaml

from simulator.battery.enums import EvidenceClass, Quantity, UncertaintyKind
from simulator.battery.migrate import wt_pct_to_mole_fraction
from tests.battery import factories
from tools.validate_literature_extracts import validate_extract_document


REPO_ROOT = Path(__file__).resolve().parents[1]
EXTRACT = (
    REPO_ROOT
    / "data/literature/extracts/floss-1998-corundum-hibonite-evaporation-residues.yaml"
)
TABLE_CELLS = (
    "tables/floss-1998-corundum-hibonite-evaporation-residues/"
    "floss-1998-corundum-hibonite-evaporation-residues-cell-audit.csv"
)


def _source_observation(document: dict, observation_id: str) -> dict:
    return next(
        observation
        for species in document["species"].values()
        for observation in species.get("observations", [])
        if observation["observation_id"] == observation_id
    )


def _source_context(document: dict, observation_id: str) -> dict:
    return next(
        context
        for species in document["species"].values()
        for context in species.get("context", [])
        if context["observation_id"] == observation_id
    )


def _migrated_observation(result, source_observation_id: str):
    return next(
        observation
        for observation in result.observations.values()
        if source_observation_id in observation.observation_id
    )


def test_floss_1998_render_pins_conditions_and_run_count() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    assert validate_extract_document(
        document,
        path=EXTRACT,
        expected_source_id=EXTRACT.stem,
        pre_policy_ids=set(),
        check_fidelity_match=True,
    ) == []
    assert len(document["experiments"]) == 18  # Table 1: 13 MH, 3 CA6, 2 RTE runs.
    mass_loss_rows = [
        observation
        for observation in document["species"]["unknown"]["observations"]
        if observation["observation_id"].startswith("floss_1998_table1_")
    ]
    assert len(mass_loss_rows) == 18

    mh1_mass_loss = _source_observation(
        document, "floss_1998_table1_mh_1_mass_loss"
    )
    table4_alumina = _source_observation(
        document, "floss_1998_p005_t04_r02_c02_mh_1_al2o3"
    )
    table6_hafnia = _source_observation(
        document, "floss_1998_p010_t06_r28_c03_ca6_1_hf"
    )
    natural_gd = [
        observation
        for observation in document["species"]["Gd"]["observations"]
        if observation["locator"].get("row") == "Gd*"
    ]
    ca6_gd = [
        observation
        for observation in document["species"]["Gd"]["observations"]
        if observation["locator"].get("row") == "Gd"
        and observation["locator"].get("table") == "6"
    ]
    rte13_yb = _source_context(
        document, "floss_1998_context_0678"
    )

    assert len(natural_gd) == 13, [row["observation_id"] for row in natural_gd]
    assert len(ca6_gd) == 3, [row["observation_id"] for row in ca6_gd]
    for row in natural_gd:
        assert row["values"]["analyte"] == "Gd"
        assert row["values"]["method_class"] == "quoted_attributed"
        assert "interpolated" in row["values"]["attribution"]
        assert row["values"]["series"][0]["interpolated"] is True
        assert row["locator"]["row"] == "Gd*"
    assert natural_gd[0]["values"]["series"][0]["residue_ppm"] == "35"
    assert natural_gd[0]["locator"]["page"] == 9
    for row in ca6_gd:
        assert row["values"]["analyte"] == "Gd"
        assert row["values"]["method_class"] == "measured_direct"
        assert row["locator"]["row"] == "Gd"
        assert "interpolated" not in row["values"]["series"][0]
        assert "attribution" not in row["values"]
        assert row["attribution"] == "present work"
    ca6_gd_1 = _source_observation(
        document, "floss_1998_p010_t06_r44_c03_ca6_1_gd"
    )
    assert ca6_gd_1["values"]["series"][0]["residue_ppm"] == "126"
    assert ca6_gd_1["values"]["series"][0]["sigma"] == "13"
    assert ca6_gd_1["locator"]["page"] == 10

    assert rte13_yb["type"] == "typed_refusal"
    assert rte13_yb["values"]["status"] == "upper_limit"
    assert rte13_yb["values"]["sample_id"] == "RTE-13"
    assert rte13_yb["values"]["element"] == "Yb"
    assert rte13_yb["values"]["value_as_printed"] == "1598"
    assert rte13_yb["values"]["bound_operator"] == "<="
    assert "cannot represent a bound-valued residue_ppm cell" in rte13_yb["values"]["reason"]
    assert rte13_yb["locator"]["page"] == 13
    assert rte13_yb["locator"]["table"] == "8"

    mh8_table7_contexts = [
        row
        for species in document["species"].values()
        for row in species.get("context", [])
        if row["type"] in {"censored_trace_value", "not_reported_cell"}
        and row["locator"].get("table") == "7"
        and row["values"].get("sample_id") == "MH-8"
    ]
    assert len(mh8_table7_contexts) == 9
    assert all(row["locator"]["column"] == "MH-8*" for row in mh8_table7_contexts)

    all_rows = [
        row
        for species in document["species"].values()
        for row in species.get("observations", [])
    ]
    assert all(row["locator"]["source_path"] == TABLE_CELLS for row in all_rows)
    microprobe_precision = {
        "Al2O3": "0.9",
        "CaO": "1.3",
        "TiO2": "1.3",
        "FeO": "1.8",
        "SiO2": "4.7",
        "MgO": "1.6",
        "La2O3": "7.4",
        "CeO2": "16.3",
        "Pr2O3": "7.1",
        "Nd2O3": "17.4",
        "ThO2": "6.7",
    }
    microprobe_rows = [
        row
        for row in all_rows
        if row["locator"].get("table") in {"3", "4"}
        and row["values"].get("analytical_method_as_printed")
        == "electron microprobe WDS"
        and row["values"].get("analyte") in microprobe_precision
    ]
    assert len(microprobe_rows) == 60
    assert sum(row["locator"]["table"] == "3" for row in microprobe_rows) == 12
    assert sum(row["locator"]["table"] == "4" for row in microprobe_rows) == 48
    for row in microprobe_rows:
        precision = microprobe_precision[row["values"]["analyte"]]
        uncertainty = row["uncertainty"]
        assert uncertainty["method_precision_relative_1sigma_pct_as_printed"] == precision
        assert uncertainty["basis_as_printed"] == "relative standard deviation (%)"
        assert uncertainty["confidence_level"] == "one_sigma"
        assert uncertainty["replicate_analyses"] == 10
        assert uncertainty["sample_scope_as_printed"] == "one Madagascar hibonite grain"
        assert uncertainty["precision_scope"] == "method_level_not_cell_specific"
        assert uncertainty["cell_specific_uncertainty"] == "not reported"
        assert uncertainty["locator"]["page"] == 2
        assert uncertainty["locator"]["pdf_page_index"] == 1
        assert uncertainty["locator"]["published_page"] == 192

    one_sigma_rows = [
        row
        for row in all_rows
        if row.get("uncertainty", {}).get("note") == "1σ as printed"
    ]
    assert len(one_sigma_rows) == 267
    assert all(
        row["uncertainty"]["confidence_level"] == "one_sigma"
        for row in one_sigma_rows
    )
    unspecified_confidence_rows = [
        row
        for row in all_rows
        if "confidence level not stated"
        in row.get("uncertainty", {}).get("note", "")
    ]
    assert unspecified_confidence_rows
    assert all(
        "confidence_level" not in row["uncertainty"]
        for row in unspecified_confidence_rows
    )
    lower_panel_headers = {
        "4": (17, {2: "MH-7", 3: "MH-12", 4: "MH-16", 5: "MH-15", 6: "MH-14", 7: "CA6-1", 8: "CA6-2", 9: "CA6-4"}, 41),
        "5": (15, {2: "MH-7", 3: "MH-12", 4: "MH-16", 5: "MH-15", 6: "MH-14", 7: "CA6-1", 8: "CA6-2", 9: "CA6-4"}, 31),
        "7": (28, {2: "MH-3", 3: "MH-10", 4: "MH-6", 5: "MH-8*", 6: "MH-7"}, 69),
    }
    for table, (first_row, headers, expected_count) in lower_panel_headers.items():
        lower_rows = [
            row
            for row in all_rows
            if row["locator"].get("table") == table
            and int(row["locator"].get("table_row_number", 0)) >= first_row
        ]
        assert len(lower_rows) == expected_count, [
            row["observation_id"] for row in lower_rows
        ]
        for row in lower_rows:
            column_number = row["locator"]["table_column_number"]
            assert row["locator"]["column"] == headers[column_number]
            for point in row["values"].get("series") or []:
                pressure_locator = point["point_conditions"]["total_pressure_Pa"]["locator"]
                assert pressure_locator["column"] == row["locator"]["column"]

    table5_alumina = _source_observation(
        document, "floss_1998_p006_t05_r15_c02_mh_7_al2o3"
    )
    table4_lower_alumina = _source_observation(
        document, "floss_1998_p005_t04_r17_c02_mh_7_al2o3"
    )
    table7_hafnia = _source_observation(
        document, "floss_1998_p011_t07_r34_c02_mh_3_hf"
    )
    assert table4_lower_alumina["values"]["series"][0]["Al2O3_wt_pct"] == "76.46"
    assert table4_lower_alumina["locator"]["column"] == "MH-7"
    assert table5_alumina["values"]["series"][0]["Al2O3_wt_pct"] == "82.88"
    assert table5_alumina["locator"]["column"] == "MH-7"
    assert table7_hafnia["values"]["series"][0]["residue_ppm"] == "110"
    assert table7_hafnia["locator"]["column"] == "MH-3"

    # Values and coordinates checked against the page renders: Table 1 p. 2,
    # Table 4 p. 5, and Table 6 p. 10 (printed page numbers 192, 195, 200).
    assert mh1_mass_loss["values"]["mass_loss_pct"] == "37.5"
    assert mh1_mass_loss["units"] == "%"
    assert mh1_mass_loss["locator"]["page"] == 2
    assert mh1_mass_loss["locator"]["table"] == "1"
    assert (mh1_mass_loss["locator"]["table_row_number"], mh1_mass_loss["locator"]["table_column_number"]) == (4, 3)

    assert table4_alumina["values"]["series"][0]["Al2O3_wt_pct"] == "86.09"
    assert table4_alumina["locator"]["page"] == 5
    assert table4_alumina["locator"]["table"] == "4"
    assert (table4_alumina["locator"]["table_row_number"], table4_alumina["locator"]["table_column_number"]) == (2, 2)

    assert table6_hafnia["values"]["series"][0]["residue_ppm"] == "32"
    assert table6_hafnia["values"]["series"][0]["sigma"] == "36"
    assert table6_hafnia["locator"]["page"] == 10
    assert table6_hafnia["locator"]["table"] == "6"
    assert table6_hafnia["locator"]["column"] == "CA6-1"
    assert (table6_hafnia["locator"]["table_row_number"], table6_hafnia["locator"]["table_column_number"]) == (28, 3)

    ca6_experiment = next(
        experiment
        for experiment in document["experiments"]
        if experiment["sample"]["sample_id"] == "CA6-1"
    )
    ca6_start = ca6_experiment["sample"]["initial_composition"]
    assert ca6_start["state"]["value"]["amount_basis"] == "mass_percent"
    assert ca6_start["state"]["value"]["components"] == [
        ["Al2O3", "89.26"],
        ["CaO", "8.35"],
        ["TiO2", "1.59"],
        ["MgO", "0.80"],
        ["Y2O3", "0.02"],
        ["ZrO2", "0.02"],
        ["HfO2", "0.02"],
    ]
    omitted_note = ca6_start["locator"]["note"]
    assert "aggregate REE2O3 0.28 wt%" in omitted_note
    assert "not a canonical component formula" in omitted_note
    assert "without wt% renormalization" in omitted_note
    assert ca6_start["locator"]["page"] == 2
    assert ca6_start["locator"]["pdf_page_index"] == 1
    assert ca6_start["locator"]["source_sha256"] == (
        "95b2fcfb9c4aa4bd1a001f0e86994506a0a20f3d22c222867abbb49dc3b29fd0"
    )
    ca6_printed = ca6_experiment["sample"]["printed_composition"]
    assert ca6_printed["state"]["value"] == {
        "Al2O3": "89.26",
        "CaO": "8.35",
        "TiO2": "1.59",
        "MgO": "0.80",
        "Y2O3": "0.02",
        "ZrO2": "0.02",
        "HfO2": "0.02",
    }
    assert ca6_printed["locator"]["page"] == 2
    assert ca6_printed["locator"]["pdf_page_index"] == 1
    assert ca6_printed["locator"]["source_sha256"] == (
        "95b2fcfb9c4aa4bd1a001f0e86994506a0a20f3d22c222867abbb49dc3b29fd0"
    )
    table2_ca6 = {
        row["values"]["oxide_as_printed"]: row["values"]["synthetic_CA6_as_printed"]
        for row in document["species"]["unknown"]["context"]
        if row["type"] == "starting_composition_analysis"
        and "oxide_as_printed" in row["values"]
    }
    assert table2_ca6 == {
        "Al2O3": "89.26",
        "CaO": "8.35",
        "TiO2": "1.59",
        "MgO": "0.80",
        "REE2O3": "0.28",
        "Y2O3": "0.02",
        "ZrO2": "0.02",
        "HfO2": "0.02",
        "FeO": "-",
        "SiO2": "-",
        "ThO2": "-",
    }

    migrator = factories.migrate_one_extract(REPO_ROOT, EXTRACT)
    migrator.finalize()
    result = migrator.result
    assert len(result.experiments) == 18
    assert len(result.observations) == 641
    assert sum(len(rows) for rows in result.context_by_work.values()) == 677
    assert not result.validation.hard_issues

    method_context = next(
        context
        for rows in result.context_by_work.values()
        for context in rows
        if context["observation_id"] == "floss_1998_context_0675"
    )
    precision_context = method_context["values"][
        "individual_phase_major_minor_precision"
    ]
    assert precision_context == {
        "relative_1sigma_standard_deviation_pct_as_printed": microprobe_precision,
        "basis_as_printed": "relative standard deviation (%)",
        "confidence_level": "one_sigma",
        "replicate_analyses": 10,
        "sample_scope_as_printed": "one Madagascar hibonite grain",
        "locator": {
            "source_path": (
                "corpus/raw/floss-1998-corundum-hibonite-evaporation-residues/"
                "floss-1998-corundum-hibonite-evaporation-residues.pdf"
            ),
            "page": 2,
            "pdf_page_index": 1,
            "published_page": 192,
            "section": "Analytical procedure",
            "note": (
                "Relative 1σ standard deviations from ten replicate analyses "
                "of one Madagascar hibonite grain."
            ),
        },
    }

    expected_migrated_values = (
        ("floss_1998_table1_mh_1_mass_loss", Decimal("0.375")),
        ("floss_1998_p005_t04_r02_c02_mh_1_al2o3", Decimal("86.09")),
        ("floss_1998_p010_t06_r28_c03_ca6_1_hf", Decimal("32")),
    )
    for source_id, expected in expected_migrated_values:
        assert _migrated_observation(result, source_id).value.point == expected
    for source_row in microprobe_rows:
        migrated = _migrated_observation(result, source_row["observation_id"])
        assert migrated.uncertainty.kind is UncertaintyKind.PRINTED
        assert migrated.uncertainty.value is None
        assert migrated.uncertainty.verbatim == source_row["uncertainty"]
        assert migrated.uncertainty.verbatim["locator"]["page"] == 2
        assert migrated.uncertainty.verbatim["locator"]["published_page"] == 192
    for source_row in (mh1_mass_loss, table4_alumina, table6_hafnia):
        migrated = _migrated_observation(result, source_row["observation_id"])
        assert migrated.locator.page == source_row["locator"]["page"]
        assert migrated.locator.table == source_row["locator"]["table"]

    migrated_hafnia = _migrated_observation(
        result, table6_hafnia["observation_id"]
    )
    assert migrated_hafnia.uncertainty.kind is UncertaintyKind.PRINTED
    assert migrated_hafnia.uncertainty.verbatim["confidence_level"] == "one_sigma"

    for row in natural_gd:
        migrated = _migrated_observation(result, row["observation_id"])
        assert migrated.identity.species.formula == "Gd"
        assert migrated.evidence.class_.value is EvidenceClass.QUOTED_ATTRIBUTED
    for row in ca6_gd:
        migrated = _migrated_observation(result, row["observation_id"])
        assert migrated.identity.species.formula == "Gd"
        assert migrated.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
        assert migrated.evidence.attribution is None

    assert not any(
        "floss_1998_p013_t08_r23_c06_rte_13_yb" in observation.observation_id
        for observation in result.observations.values()
    )
    for source_row, expected_column in (
        (table4_lower_alumina, "MH-7"),
        (table5_alumina, "MH-7"),
        (table7_hafnia, "MH-3"),
    ):
        migrated = _migrated_observation(result, source_row["observation_id"])
        assert migrated.locator.table == source_row["locator"]["table"]
        assert expected_column in migrated.locator.note

    mass_loss = _migrated_observation(result, "floss_1998_table1_mh_1_mass_loss")
    assert mass_loss.identity.quantity.value is Quantity.MASS_LOSS_FRACTION
    assert mass_loss.identity.temperature_K.value == Decimal("2373.15")

    source_rows = {
        row["observation_id"]: row
        for species in document["species"].values()
        for row in species.get("observations", [])
    }
    assert len(source_rows) == len(result.observations) == 641
    for observation in result.observations.values():
        source_id = next(
            source_id
            for source_id in source_rows
            if source_id in observation.observation_id
        )
        source_row = source_rows[source_id]
        source_conditions = source_row.get("point_conditions")
        if source_conditions is None:
            source_series = source_row["values"]["series"]
            assert len(source_series) == 1
            source_conditions = source_series[0]["point_conditions"]
        printed_temperature = source_conditions["temperature_C"]
        assert printed_temperature["state"]["tag"] == "value"
        assert printed_temperature["locator"]["table"]
        assert printed_temperature["locator"]["page"]
        assert printed_temperature["locator"]["row"]
        assert "°C" in printed_temperature["locator"]["column"]
        source_values = source_row["values"]
        row_temperatures = [
            source_values["T_C"]
        ] if source_values.get("T_C") is not None else []
        row_temperatures.extend(
            point["T_C"]
            for point in source_values.get("series", [])
            if point.get("T_C") is not None
        )
        if row_temperatures:
            assert all(
                Decimal(row_temperature)
                == Decimal(printed_temperature["state"]["value"])
                for row_temperature in row_temperatures
            )

        conditions = observation.point_conditions or {}
        temperature = conditions["temperature_K"]
        assert temperature.state.tag.value == "value"
        assert temperature.locator is not None
        assert temperature.state.value == (
            Decimal(printed_temperature["state"]["value"]) + Decimal("273.15")
        )
        assert observation.identity.temperature_K.value == temperature.state.value
        duration = conditions["duration_min"]
        assert duration.state.tag.value == "unknown"
        assert duration.state.value is None
        assert duration.locator is not None
        pressure = conditions.get("total_pressure_Pa")
        assert pressure is None or pressure.state.tag.value == "unknown"
        assert pressure is None or pressure.state.value is None
        identity = observation.identity
        if "_ca6_" in observation.observation_id:
            assert conditions["composition"].state.is_value
            experiment = result.experiments[observation.experiment_id]
            starting = experiment.sample.initial_composition
            assert starting is not None and starting.state.is_value
            assert starting.locator is not None
            assert starting.state.value.components == wt_pct_to_mole_fraction(
                {
                    "Al2O3": Decimal("89.26"),
                    "CaO": Decimal("8.35"),
                    "TiO2": Decimal("1.59"),
                    "MgO": Decimal("0.80"),
                    "ZrO2": Decimal("0.02"),
                }
            ).components
            assert starting.locator.page == 2
            assert starting.locator.table == "2"
        else:
            assert identity.composition.is_unknown
        for axis in (identity.total_pressure_Pa, identity.fO2_Pa):
            assert axis.tag.value == "unknown"
            assert axis.value is None
        assert identity.temperature_K.value is not None

    for experiment in result.experiments.values():
        assert experiment.pressure_environment.total_pressure_Pa.state.tag.value == "unknown"
        assert experiment.pressure_environment.total_pressure_Pa.state.value is None

    work_id = result.aliases[document["source_id"]]
    sample_ids_by_experiment_id = {
        f"{work_id}::experiment::{source_experiment['experiment_id']}": (
            source_experiment["sample"]["sample_id"]
        )
        for source_experiment in document["experiments"]
    }
    natural_runs = {
        experiment_id: result.experiments[experiment_id]
        for experiment_id, sample_id in sample_ids_by_experiment_id.items()
        if sample_id.startswith("MH-")
    }
    assert len(natural_runs) == 13
    for observation in result.observations.values():
        experiment = result.experiments[observation.experiment_id]
        if observation.experiment_id in natural_runs:
            mass = experiment.sample.mass_kg
            assert mass is not None and mass.state.is_value
            assert mass.state.value.interval_low == Decimal("0.000063")
            assert mass.state.value.interval_high == Decimal("0.000086")
            assert mass.locator is not None
            assert mass.locator.source_path == (
                f"corpus/{document['source']['corpus_asset']}"
            )

    for experiment in result.experiments.values():
        duration = experiment.thermal_schedule.total_duration_s
        assert duration is not None and duration.state.is_value
        assert duration.state.value.interval_low == Decimal("60")
        assert duration.state.value.interval_high == Decimal("7200")
        assert duration.locator is not None
        assert duration.locator.source_path == (
            f"corpus/{document['source']['corpus_asset']}"
        )

    synthetic_sample_ids = {"CA6-1", "CA6-2", "CA6-4", "RTE-12", "RTE-13"}
    for experiment_id, sample_id in sample_ids_by_experiment_id.items():
        if sample_id in synthetic_sample_ids:
            mass = result.experiments[experiment_id].sample.mass_kg
            assert mass is not None and mass.state.is_unknown
            assert mass.locator is not None

def test_floss_initial_composition_and_duration_source_pins() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    context = document["species"]["unknown"]["context"]
    table8 = [
        row
        for row in context
        if row["type"] == "initial_trace_composition"
        and row["locator"].get("table") == "8"
        and row["locator"].get("column") == "Starting* (wt%)"
    ]
    expected_starting_values = {
        "Hf": "3.69",
        "Zr": "3.68",
        "Y": "3.69",
        "Sc": "3.69",
        "Nb": "3.68",
        "V": "3.69",
        "Sr": "3.68",
        "Ba": "3.69",
        "La": "3.68",
        "Ce": "3.68",
        "Pr": "3.68",
        "Nd": "3.68",
        "Sm": "3.69",
        "Eu": "3.68",
        "Gd": "3.68",
        "Tb": "3.69",
        "Dy": "3.68",
        "Ho": "3.69",
        "Er": "3.69",
        "Tm": "3.69",
        "Yb": "3.68",
        "Lu": "3.69",
    }
    assert len(table8) == len(expected_starting_values) == 22
    assert {
        row["values"]["element"]: row["values"]["value_as_printed"]
        for row in table8
    } == expected_starting_values
    for row in table8:
        locator = row["locator"]
        assert locator["page"] == 13
        assert locator["pdf_page_index"] == 12
        assert locator["published_page"] == 203
        assert locator["table_row_number"] >= 3
        assert locator["table_column_number"] == 2
        assert row["values"]["sample_id"] == "RTE starting mixture"
        assert row["values"]["units_as_printed"] == "wt% on an O-free basis"
        assert row["values"]["basis_note"] == (
            "Only the listed element abundances are tabulated; "
            "the paper's complete exact recipe is not given."
        )

    method = next(
        row
        for row in context
        if row["observation_id"] == "floss_1998_context_0674"
    )
    assert method["locator"]["page"] == 1
    assert method["locator"]["pdf_page_index"] == 0
    assert method["locator"]["published_page"] == 191
    assert method["values"]["duration_quote_as_printed"] == (
        "All samples were heated at 100 °C/min to their peak temperatures and "
        "held there for times between 1 and 120 min."
    )
    assert method["values"]["synthetic_CA6_recipe_quote_as_printed"] == (
        "~200 ppm each of the refractory trace elements"
    )
    assert method["values"]["synthetic_RTE_recipe_quote_as_printed"] == (
        "Two samples containing only oxides of the REE and RTE (the starting "
        "composition is given in Table 8) were also sintered at 1500 °C for "
        "2 h and then evaporated at 2400 °C."
    )

    assert len(document["experiments"]) == 18
    for experiment in document["experiments"]:
        duration = experiment["thermal_schedule"]["total_duration_s"]
        assert duration["state"] == {
            "tag": "value",
            "value": {
                "kind": "interval",
                "interval_low": "60",
                "interval_high": "7200",
            },
        }
        assert duration["locator"]["page"] == 1
        assert duration["locator"]["pdf_page_index"] == 0
        assert duration["locator"]["source_sha256"] == (
            "95b2fcfb9c4aa4bd1a001f0e86994506a0a20f3d22c222867abbb49dc3b29fd0"
        )
        assert experiment["thermal_schedule"]["duration_range_min_as_printed"] == (
            "between 1 and 120 min across runs; not assigned per run"
        )
    natural_runs = [
        experiment
        for experiment in document["experiments"]
        if experiment["sample"]["sample_id"].startswith("MH-")
    ]
    assert len(natural_runs) == 13
    for experiment in natural_runs:
        mass = experiment["sample"]["mass_kg"]
        assert mass["state"]["value"] == {
            "kind": "interval",
            "interval_low": "0.000063",
            "interval_high": "0.000086",
        }
        assert mass["locator"]["page"] == 1
        assert mass["locator"]["pdf_page_index"] == 0
        assert mass["locator"]["source_sha256"] == (
            "95b2fcfb9c4aa4bd1a001f0e86994506a0a20f3d22c222867abbb49dc3b29fd0"
        )
    synthetic_runs = [
        experiment
        for experiment in document["experiments"]
        if experiment["sample"]["sample_id"].startswith(("CA6-", "RTE-"))
    ]
    assert len(synthetic_runs) == 5
    assert all(
        experiment["sample"]["mass_kg"]["state"]
        == {"tag": "unknown", "reason": "not_published"}
        for experiment in synthetic_runs
    )
    assert all(
        experiment["sample"]["mass_kg"]["locator"]["source_sha256"]
        == "95b2fcfb9c4aa4bd1a001f0e86994506a0a20f3d22c222867abbb49dc3b29fd0"
        for experiment in synthetic_runs
    )
    rtes = {
        experiment["sample"]["sample_id"]: experiment["sample"]["initial_composition"]
        for experiment in document["experiments"]
        if experiment["sample"]["sample_id"] in {"RTE-12", "RTE-13"}
    }
    assert set(rtes) == {"RTE-12", "RTE-13"}
    for initial in rtes.values():
        assert initial["state"] == {"tag": "unknown", "reason": "not_published"}
        assert initial["locator"]["table"] == "8"
