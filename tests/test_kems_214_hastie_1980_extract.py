from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from simulator.battery.enums import (
    Engine,
    EvidenceClass,
    ExecutionState,
    Phase,
    Quantity,
    ValueKind,
)
from simulator.battery.migrate import Migrator, REPO_ROOT
from simulator.battery.score import predict_with_engine
from tests.battery.factories import migrate_one_extract
from tests.literature_extract_test_helpers import (
    assert_no_unavailable_observation_values,
    iter_locators,
)


EXTRACT = (
    Path(__file__).resolve().parents[1]
    / "data/literature/extracts/kems-214-hastie-1980-nbsir-80-2178.yaml"
)

# Independently transcribed from the 600 dpi render of Table 3, physical PDF
# page 107. The three unreadable MgOH exponents stay as printed fragments.
TABLE3_RENDER = (
    ("2077", "1.48e-5", "7.56e-6", "7.42e-7", "1.35e-8"),
    ("2077", "1.66e-5", "1.01e-5", "4.84e-7", "1.53e-8"),
    ("2022", "6.10e-6", "1.47e-6", "9.73e-7", "3.34- ["),
    ("2022", "5.14e-6", "2.64e-7", "1.19e-6", "1.09- ["),
    ("2029", "6.92e-6", "1.63e-6", "1.07e-6", "4.50e-9"),
    ("2054", "9.73e-6", "1.47e-6", "1.75e-6", "6.16- ["),
    ("2054", "1.32e-5", "6.16e-6", "1.10e-6", "1.44e-8"),
    ("2054", "1.81e-5", "1.10e-5", "7.12e-7", "2.40e-8"),
    ("2054", "2.99e-5", "2.00e-5", "3.84e-7", "4.10e-8"),
    ("2054", "2.79e-5", "2.17e-5", "2.60e-7", "3.62e-8"),
    ("2107", "2.26e-5", "3.72e-6", "4.18e-6", "1.72e-8"),
    ("2107", "2.95e-5", "1.34e-5", "2.77e-6", "4.75e-8"),
    ("2098", "3.07e-5", "1.76e-5", "1.78e-6", "4.08e-8"),
    ("2167", "5.33e-5", "1.77e-5", "7.74e-6", "7.43e-8"),
    ("2167", "5.98e-5", "3.39e-5", "5.96e-6", "1.09e-7"),
)

K1_INITIAL_COMPOSITION_RENDER = {
    "Al2O3": "12.06",
    "CaO": "3.8",
    "Cr2O3": "1.3",
    "Fe2O3": "14.25",
    "K2O": "19.54",
    "MgO": "1.03",
    "Na2O": "0.47",
    "SO3": "0.21",
    "SiO2": "46.82",
    "TiO2": "0.52",
}


def _document() -> dict:
    return yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))


def _table3_grid(document: dict) -> tuple[tuple[str | None, ...], ...]:
    rows: list[list[str | None]] = [
        [None, None, None, None, None] for _ in TABLE3_RENDER
    ]
    species_columns = {"Mg": 1, "H2O": 2, "MgOH": 4}
    for species, column in species_columns.items():
        observation = next(
            item
            for item in document["species"][species]["observations"]
            if item["observation_id"] == f"hastie_1980_table3_{species}_partial_pressure"
        )
        for point in observation["values"]["points"]:
            row_index = int(point["locator"]["row"]) - 1
            rows[row_index][0] = str(point["T_K_as_printed"])
            rows[row_index][column] = str(point["pressure_atm"])
            if rows[row_index][3] is None:
                rows[row_index][3] = str(
                    point["point_conditions"]["oxygen_partial_pressure"]["value"]
                )

    for item in document["species"]["MgOH"]["context"]:
        if not item["observation_id"].startswith(
            "hastie_1980_appb_table3_MgOH_pressure_unreadable_"
        ):
            continue
        row_index = int(item["locator"]["row"]) - 1
        rows[row_index][0] = str(item["values"]["temperature_K_as_printed"])
        rows[row_index][4] = str(item["values"]["pressure_as_printed"])

    return tuple(tuple(row) for row in rows)


def _assert_table3_matches(expected, actual) -> None:
    assert actual == expected


def test_table3_transcription_and_both_cell_mutations_are_detected() -> None:
    document = _document()
    actual = _table3_grid(document)
    _assert_table3_matches(TABLE3_RENDER, actual)

    changed_render_pin = list(TABLE3_RENDER)
    changed_render_pin[0] = ("2077", "1.49e-5", *TABLE3_RENDER[0][2:])
    with pytest.raises(AssertionError):
        _assert_table3_matches(tuple(changed_render_pin), actual)

    changed_extract = deepcopy(document)
    changed_extract["species"]["Mg"]["observations"][0]["values"]["points"][0][
        "pressure_atm"
    ] = "1.49e-5"
    with pytest.raises(AssertionError):
        _assert_table3_matches(TABLE3_RENDER, _table3_grid(changed_extract))


def test_k1_initial_composition_and_mgo_reservoir_are_pinned_to_printed_source() -> None:
    document = _document()
    k_point = document["species"]["K"]["observations"][0]["values"]["points"][0]
    conditions = k_point["point_conditions"]
    starting = conditions["starting_composition"]
    assert starting["state"]["tag"] == "value"
    assert starting["state"]["value"] == {
        "amount_basis": "mass_percent",
        "components": K1_INITIAL_COMPOSITION_RENDER,
    }
    assert starting["locator"]["page"] == 97
    assert starting["locator"]["published_page"] == 11

    run_state = conditions["composition"]
    assert run_state["state"]["tag"] == "unknown"
    assert "run-state composition at 1466 K is not reported" in run_state["state"]["reason"]

    mg_values = document["species"]["Mg"]["observations"][0]["values"]
    assert len(mg_values["points"]) == 15
    assert mg_values["reservoir_formula"] == "MgO"
    assert mg_values["reservoir"] == {
        "formula": "MgO",
        "phase": {"tag": "value", "value": "cr"},
        "polymorph": {"tag": "unknown", "reason": "polymorph_not_stated_in_paper"},
    }
    assert mg_values["reservoir_as_printed"] == "MgO(s) in the MgO + H2 system"
    assert mg_values["reservoir"]["phase"]["value"] == "cr"


def test_mgoh_reservoir_migrates_and_removing_it_restores_refusal(tmp_path) -> None:
    document = _document()
    mgoh_values = document["species"]["MgOH"]["observations"][0]["values"]
    assert mgoh_values["reservoir_as_printed"] == "MgO(s)"
    assert mgoh_values["reservoir"] == {
        "formula": "MgO",
        "phase": {"tag": "value", "value": "cr"},
        "polymorph": {"tag": "unknown", "reason": "polymorph_not_stated_in_paper"},
    }
    fidelity_pin = next(
        sample
        for sample in document["fidelity_samples"]
        if sample.get("path", "").endswith("values.reservoir_as_printed")
    )
    assert fidelity_pin["value"] == "MgO(s)"

    migrator = migrate_one_extract(
        REPO_ROOT,
        EXTRACT,
        index={document["source_id"]: dict(document["source"])},
        aliases={},
    )
    migrator.finalize()
    migrated = next(
        row for row in migrator.result.observations.values()
        if "hastie_1980_table3_MgOH_partial_pressure" in row.observation_id
    )
    assert migrated.identity.reservoir.is_value
    assert migrated.identity.reservoir.value.formula == "MgO"
    assert migrated.identity.reservoir.value.phase.value == "cr"
    with_reservoir = predict_with_engine(Engine.VAPOROCK, migrated)
    assert with_reservoir.execution.state is not ExecutionState.NOT_PROBED
    assert with_reservoir.refusal_detail.get("reason") != "composition_not_stated_pure_reservoir"

    mutated = deepcopy(document)
    mutated_values = mutated["species"]["MgOH"]["observations"][0]["values"]
    for field in ("reservoir_formula", "reservoir", "reservoir_as_printed"):
        mutated_values.pop(field)
    mutated["fidelity_samples"] = [
        sample
        for sample in mutated["fidelity_samples"]
        if not sample.get("path", "").endswith("values.reservoir_as_printed")
    ]
    root = tmp_path / "mutated"
    path = root / "data/literature/extracts" / EXTRACT.name
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump(mutated, sort_keys=False), encoding="utf-8")
    mutated_migrator = migrate_one_extract(
        root,
        path,
        index={mutated["source_id"]: dict(mutated["source"])},
        aliases={},
    )
    mutated_migrator.finalize()
    mutated_row = next(
        row for row in mutated_migrator.result.observations.values()
        if "hastie_1980_table3_MgOH_partial_pressure" in row.observation_id
    )
    prediction = predict_with_engine(Engine.VAPOROCK, mutated_row)
    assert prediction.refusal_detail["reason"] == "composition_not_stated_pure_reservoir"


def test_isolated_migration_pins_species_temperature_and_oxygen_conditions() -> None:
    migrator = Migrator(root=REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()

    result = migrator.result
    observations = tuple(result.observations.values())
    assert len(observations) == 43
    assert_no_unavailable_observation_values(observations)
    assert not result.validation.hard_issues
    assert not result.registry_issues

    expected_counts = {"K": 1, "Mg": 15, "H2O": 15, "MgOH": 12}
    for formula, expected_count in expected_counts.items():
        rows = [row for row in observations if row.identity.species.formula == formula]
        assert len(rows) == expected_count
        assert all(row.identity.quantity.value is Quantity.P_PARTIAL for row in rows)
        assert all(row.identity.species.phase.value is Phase.G for row in rows)
        assert all(row.identity.temperature_K.is_value for row in rows)
        assert all(row.evidence.class_.value is EvidenceClass.MEASURED_TABULATED for row in rows)
        assert all(row.point_conditions is not None for row in rows)
        assert all("temperature_K" in row.point_conditions for row in rows)
        assert all("oxygen_partial_pressure" in row.point_conditions for row in rows)
        assert all(
            row.point_conditions["oxygen_partial_pressure"].state.value.kind
            is ValueKind.POINT
            for row in rows
        )

    k_point = next(row for row in observations if row.identity.species.formula == "K")
    assert k_point.identity.temperature_K.value == Decimal("1466")
    assert k_point.point_conditions["oxygen_partial_pressure"].state.value.approximate
    assert k_point.point_conditions["composition"].state.is_unknown
    starting = k_point.point_conditions["starting_composition"]
    assert starting.state.is_value
    assert starting.locator is not None
    assert starting.locator.page == 97

    mg_rows = [row for row in observations if row.identity.species.formula == "Mg"]
    assert len(mg_rows) == 15
    for row in mg_rows:
        reservoir = row.identity.reservoir
        assert reservoir.is_value
        assert reservoir.value.formula == "MgO"
        assert reservoir.value.phase.value is Phase.CR
        assert reservoir.value.polymorph.is_unknown


def test_deferred_figures_have_metadata_but_no_numeric_points() -> None:
    document = _document()
    figure_records = [
        record
        for block in document["species"].values()
        for record in block.get("context", [])
        if record.get("type") == "figure_record"
    ]
    assert len(figure_records) == 17
    for record in figure_records:
        values = record["values"]
        assert values["quantity"]
        assert values["species"]
        assert values["phase"]
        assert values["temperature_as_printed"]
        assert values["axes_as_printed"]
        assert values["caption_as_printed"]
        assert values["panel"]
        assert values["series"]
        assert values["attribution"]
        assert values["digitisation"] == "deferred to a figure pass"
        assert "points" not in values

    locators = list(iter_locators(document))
    assert locators
    assert all(loc["page"] == loc["pdf_page_index"] + 1 for loc in locators)
    secondary = [
        point["also_reported_at"]
        for species in ("Mg", "H2O", "MgOH")
        for observation in document["species"][species]["observations"]
        for point in observation["values"]["points"]
        if "also_reported_at" in point
    ]
    assert len(secondary) == 3
    assert all(locator["table"] == "2" and locator["page"] == 106 for locator in secondary)


def test_figure5_and_figure6_comparison_curves_remain_contextual_literature_data() -> None:
    document = _document()
    figures = {
        record["observation_id"]: record
        for block in document["species"].values()
        for record in block.get("context", [])
        if record.get("type") == "figure_record"
    }
    expected_series = {
        "hastie_1980_appb_fig5_initial_volatiles": {
            5: "K2CO3(l)",
            6: "KAlO2(s)",
        },
        "hastie_1980_appb_fig6_K_pressure_temperature": {
            3: "K2SO4(l)",
            4: "K2CO3(l)",
            5: "KAlO2(s)",
            6: "K2O·9Al2O3−Al2O3(s)",
        },
    }
    for observation_id, indexed_names in expected_series.items():
        figure = figures[observation_id]
        assert figure["values"]["method_class"] == "figure_only"
        for index, expected_name in indexed_names.items():
            series = figure["values"]["series"][index]
            assert series["name"] == expected_name
            assert series["evidence_class"] == "quoted_attributed"
            assert series["marker_count"] == 0


def test_k2o_activity_coefficient_uses_inferred_liquid_reference() -> None:
    document = _document()
    record = next(
        item
        for item in document["species"]["K2O"]["context"]
        if item["observation_id"] == "hastie_1980_appb_fig7_K2O_activity_coefficient"
    )
    standard_state = record["values"]["standard_state"]
    assert standard_state["phase"] == "liquid"
    assert standard_state["inferred"] is True
    assert "919 K" in standard_state["basis"]
    assert "Natola and Touzain" in standard_state["basis"]
    assert "1200–1900 K" in standard_state["basis"]
    assert "281 K" in standard_state["transition_notice"]
