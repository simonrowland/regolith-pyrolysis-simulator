from __future__ import annotations

from collections import Counter
from copy import deepcopy
from decimal import Decimal

import pytest
import yaml

from simulator.battery.enums import MethodToken, Quantity, ValueKind
from simulator.battery.migrate import (
    REPO_ROOT,
    convert_pressure_to_pa,
    wt_pct_to_mole_fraction,
)
from tests.battery.factories import migrate_one_extract
from tests.helpers.corpus_paths import regolith_corpus_root
from tests.helpers.pdf_text import pdftotext_page_text
from tools.validate_literature_extracts import check_all_fidelity_samples_match


SID = "georges-2000-potassium-evaporation-thesis"
EXTRACT = REPO_ROOT / "data/literature/extracts" / f"{SID}.yaml"
COMPONENTS = ("MgO", "Al2O3", "SiO2", "K2O", "CaO")
SOURCE_SHA256 = "edd9d5c9a507f6113f166ee00e80b9838930f443438c627de9834f6ff6651462"
STARTING_COMPOSITIONS = {
    "CMAS1": {"MgO": "11.23", "Al2O3": "14.53", "SiO2": "57.76", "CaO": "14.48"},
    "CMASK1": {
        "MgO": "10.08",
        "Al2O3": "14.67",
        "SiO2": "43.59",
        "K2O": "17.81",
        "CaO": "12.58",
    },
    "CS": {"SiO2": "36.30", "Al2O3": "11.80", "MgO": "5.90", "CaO": "46.00"},
    "Cs": {"SiO2": "36.30", "Al2O3": "11.80", "MgO": "5.90", "CaO": "46.00"},
}
STARTING_COMPOSITION_COUNTS = {"CMAS1": 200, "CMASK1": 128, "CS": 48, "Cs": 4}
APPROXIMATE_SAMPLE_MASS_KG = "0.000020"
TABLE_III_1_STARTING_CELLS = {
    ("CMAS1", "MgO"): "11.23",
    ("CMAS1", "Al2O3"): "14.53",
    ("CMAS1", "SiO2"): "57.76",
    ("CMAS1", "CaO"): "14.48",
    ("CMASK1", "MgO"): "10.08",
    ("CMASK1", "Al2O3"): "14.67",
    ("CMASK1", "SiO2"): "43.59",
    ("CMASK1", "K2O"): "17.81",
    ("CMASK1", "CaO"): "12.58",
}
CS_THEORETICAL_STARTING_CELLS = {
    "SiO2": "36.53",
    "Al2O3": "12.00",
    "MgO": "5.97",
    "CaO": "45.50",
}
CS_SYNTHETIC_STARTING_CELLS = {
    "SiO2": "36.30",
    "Al2O3": "11.80",
    "MgO": "5.90",
    "CaO": "46.00",
}
POTASSIUM_PRESSURE_QUANTITY = "potassium_partial_pressure_as_published"
ANNEX_III_SAMPLES = {
    "CS": "georges-2000-annex-iii-19CMS-n-198.48-CS-r003",
    "CMS1": "georges-2000-annex-iii-19CMS-n-198.48-CMS1-r005",
    "CMS2": "georges-2000-annex-iii-19CMS-n-198.48-CMS2-r007",
    "CMS3": "georges-2000-annex-iii-19CMS-n-198.48-CMS3-r009",
    "CMS4": "georges-2000-annex-iii-19CMS-n-198.48-CMS4-r011",
}
ANNEX_III_GRID = {
    "CS": {"MgO": "5.77", "Al2O3": "11.60", "SiO2": "36.24", "K2O": "0.49", "CaO": "45.11"},
    "CMS1": {"MgO": "9.18", "Al2O3": "0.02", "SiO2": "42.98", "K2O": "0.70", "CaO": "45.20"},
    "CMS2": {"MgO": "9.70", "Al2O3": "0.01", "SiO2": "47.65", "K2O": "2.08", "CaO": "39.24"},
    "CMS3": {"MgO": "9.38", "Al2O3": "0.02", "SiO2": "52.23", "K2O": "4.38", "CaO": "33.72"},
    "CMS4": {"MgO": "9.17", "Al2O3": "0.02", "SiO2": "55.01", "K2O": "7.44", "CaO": "27.31"},
}
# Annex III's separate ion-probe K2O column is used when the electron probe was
# below its detection limit; row 13 is one such printed sample.
ANNEX_III_ION_PROBE_SAMPLE = {
    "MgO": "5.49",
    "Al2O3": "10.92",
    "SiO2": "36.47",
    "K2O": "0.19",
    "CaO": "46.00",
}
ANNEX_III_NON_CS_SAMPLE = {
    "MgO": "9.57",
    "Al2O3": "0.01",
    "SiO2": "54.16",
    "K2O": "5.75",
    "CaO": "28.85",
}
ANNEX_III_THRESHOLD_SAMPLE = {
    "MgO": "5.29",
    "Al2O3": "10.62",
    "SiO2": "35.50",
    "K2O": "0.30",
    "CaO": "45.73",
}
ANNEX_III_ION_SELECTION_RULE = (
    "K2O uses the printed ion-probe mean because the electron-probe value "
    "was below 0.3 wt%."
)
# r117's ion mean equals its electron mean numerically, but the table prints both.
ANNEX_III_ION_SELECTION_ROWS = {
    "r013",
    "r021",
    "r025",
    "r045",
    "r055",
    "r063",
    "r077",
    "r085",
    "r095",
    "r117",
    "r135",
    "r145",
    "r155",
    "r199",
    "r209",
}


def _annex_iii_grid(document: dict) -> dict[str, dict[str, str]]:
    sample_names = {sample_id: composition for composition, sample_id in ANNEX_III_SAMPLES.items()}
    grid: dict[str, dict[str, str]] = {}
    for row in document["species"]["SiO2"]["observations"]:
        values = row["values"]
        if values["quantity"] != Quantity.EQUILIBRIUM_PHASE_COMPOSITION.value:
            continue
        sample_id = values.get("sample_id")
        if sample_id not in sample_names:
            continue
        composition = sample_names[sample_id]
        formula = values["formula"]
        assert formula in COMPONENTS
        assert values["run_id"] == "19CMS-n"
        assert values["composition_id"] == composition
        assert values["T_C"] == "1410"
        conditions = values["point_conditions"]
        assert conditions["duration_min"]["state"]["value"] == "198.48"
        assert conditions["temperature_C"]["state"]["value"] == "1410"
        assert values["log_fO2"]["value"] == "-13.9"
        grid.setdefault(composition, {})[formula] = values["component_amount"]
    return grid


def _assert_annex_iii_grid(document: dict, expected: dict[str, dict[str, str]]) -> None:
    actual = _annex_iii_grid(document)
    assert actual == expected
    assert all(set(row) == set(COMPONENTS) for row in actual.values())


def _assert_no_chapter_reprints_in_annexe_ii(document: dict) -> None:
    chapter_cells = []
    annex_cells = []
    for formula, container in document["species"].items():
        for observation in container.get("observations", []):
            for point in observation["values"].get("points", []):
                table = point.get("locator", {}).get("table")
                if table in {"III.3", "III.4"}:
                    chapter_cells.append((formula, point))
                elif table == "Annexe II":
                    annex_cells.append((formula, point))

    duplicates = []
    for formula, chapter_point in chapter_cells:
        matches = [
            point
            for annex_formula, point in annex_cells
            if annex_formula == formula
            and point.get(f"{formula}_wt_pct") == chapter_point.get(f"{formula}_wt_pct")
            and point.get("sigma") == chapter_point.get("sigma")
            and point.get("T_C") == chapter_point.get("T_C")
            and point.get("log_fO2", {}).get("value") == chapter_point.get("log_fO2", {}).get("value")
            and abs(Decimal(point["duration_min"]) - Decimal(chapter_point["duration_min"])) <= Decimal("0.05")
        ]
        duplicates.extend((formula, chapter_point["sample_id"], point["sample_id"]) for point in matches)
    assert duplicates == []


def _expected_measurements(document: dict) -> Counter:
    expected = Counter()
    for container_formula, container in document["species"].items():
        for row in container.get("observations", []):
            values = row["values"]
            quantity = values["quantity"]
            if quantity == Quantity.RESIDUE_COMPONENT_COMPOSITION.value:
                formula = values["analyte"]
                assert formula == container_formula
                for point in values["points"]:
                    expected[(quantity, formula, Decimal(point[f"{formula}_wt_pct"]), point["locator"]["page"], point["log_fO2"]["value"])] += 1
            elif quantity == Quantity.EQUILIBRIUM_PHASE_COMPOSITION.value:
                formula = values["formula"]
                assert container_formula == "SiO2"
                expected[(quantity, formula, Decimal(values["component_amount"]), row["locator"]["page"], values["log_fO2"]["value"])] += 1
            elif quantity == POTASSIUM_PRESSURE_QUANTITY:
                formula = values["formula"]
                assert container_formula == "K"
                pressure, relation = convert_pressure_to_pa(values["P_K_atm_as_published"], "atm")
                assert relation == "atm_to_Pa"
                expected[("p_partial", formula, pressure, row["locator"]["page"], values["log_fO2"]["value"])] += 1
    return expected


def test_georges_measurements_migrate_with_values_species_temperature_and_conditions() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    migrator = migrate_one_extract(REPO_ROOT, EXTRACT, index={}, aliases={})
    migrator.finalize()
    result = migrator.result
    assert not result.validation.hard_issues

    observations = [row for row in result.observations.values() if row.source_id == SID]
    assert len(observations) == 990
    counts = Counter(row.identity.quantity.value for row in observations)
    assert counts == {
        Quantity.RESIDUE_COMPONENT_COMPOSITION: 380,
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION: 602,
        Quantity.P_PARTIAL: 8,
    }

    composition_rows = [
        row
        for row in observations
        if row.identity.quantity.value is Quantity.EQUILIBRIUM_PHASE_COMPOSITION
    ]
    assert len(composition_rows) == 602
    missing_composition = [
        row.observation_id
        for row in composition_rows
        if row.identity.composition is None or not row.identity.composition.is_value
    ]
    assert missing_composition == [
        f"{SID}::georges_2000_annex_iii_r051_{formula.casefold()}"
        for formula in (*COMPONENTS, "K2O_ion_probe")
    ]
    for observation_id in missing_composition:
        row = next(row for row in composition_rows if row.observation_id == observation_id)
        assert row.identity.composition.is_unknown
        assert "kept sum=93.61 wt% is below 95 wt%" in row.identity.composition.reason

    migrated_by_id = {row.observation_id: row for row in observations}
    for row_ids, expected_wt_pct in (
        (
            [
                f"{SID}::georges_2000_annex_iii_r003_{formula.casefold()}"
                for formula in COMPONENTS
            ],
            ANNEX_III_GRID["CS"],
        ),
        (
            [
                f"{SID}::georges_2000_annex_iii_r013_{formula.casefold()}"
                for formula in COMPONENTS
            ],
            ANNEX_III_ION_PROBE_SAMPLE,
        ),
        (
            [
                f"{SID}::georges_2000_annex_iii_r033_{formula.casefold()}"
                for formula in COMPONENTS
            ],
            ANNEX_III_NON_CS_SAMPLE,
        ),
        (
            [
                f"{SID}::georges_2000_annex_iii_r071_{formula.casefold()}"
                for formula in COMPONENTS
            ],
            ANNEX_III_THRESHOLD_SAMPLE,
        ),
    ):
        expected_composition = wt_pct_to_mole_fraction(
            {formula: Decimal(amount) for formula, amount in expected_wt_pct.items()}
        )
        for observation_id in row_ids:
            row = migrated_by_id[observation_id]
            actual_composition = row.identity.composition.value
            assert actual_composition.as_map() == expected_composition.as_map()
            assert actual_composition.basis == expected_composition.basis
            assert actual_composition.amount_basis == expected_composition.amount_basis
            if "_r013_" in observation_id:
                assert (
                    actual_composition.analysis_selection_rule
                    == ANNEX_III_ION_SELECTION_RULE
                )
            else:
                assert actual_composition.analysis_selection_rule is None
            composition_condition = row.point_conditions["composition"]
            assert composition_condition.state.is_value
            assert composition_condition.locator is not None
            expected_page = 210 if "_r071_" in observation_id else 209
            assert composition_condition.locator.page == expected_page
            assert composition_condition.locator.table == "Annexe III"

    ion_selection_rows = {
        row.observation_id.rsplit("::", 1)[1].split("_")[4]
        for row in composition_rows
        if row.identity.composition is not None
        and row.identity.composition.is_value
        if row.identity.composition.value.analysis_selection_rule
        == ANNEX_III_ION_SELECTION_RULE
    }
    assert ion_selection_rows == ANNEX_III_ION_SELECTION_ROWS

    migrated = Counter()
    for observation in observations:
        quantity = observation.identity.quantity.value
        formula = observation.identity.species.formula
        assert observation.value.kind is ValueKind.POINT, observation.observation_id
        assert observation.locator is not None
        assert observation.identity.temperature_K.is_value
        assert observation.identity.temperature_K.value == Decimal("1683.15")
        conditions = observation.point_conditions or {}
        temperature = conditions["temperature_K"]
        assert temperature.state.is_value and temperature.state.value == Decimal("1683.15")
        assert temperature.locator is not None
        oxygen = conditions["fO2_log"]
        assert oxygen.state.is_value
        assert oxygen.state.value in {Decimal("-13.9"), Decimal("-16.2")}
        assert oxygen.locator is not None
        assert not any(notice.kind.value == "source_value_outside_physical_range" for notice in observation.notices)
        migrated[(quantity.value, formula, observation.value.point, observation.locator.page, str(oxygen.state.value))] += 1

    assert migrated == _expected_measurements(document)
    assert all(row.identity.species.phase.value == "l" for row in observations if row.identity.quantity.value in {Quantity.RESIDUE_COMPONENT_COMPOSITION, Quantity.EQUILIBRIUM_PHASE_COMPOSITION})
    pressure_rows = [row for row in observations if row.identity.quantity.value is Quantity.P_PARTIAL]
    assert len(pressure_rows) == 8
    assert pressure_rows[0].value.point == Decimal("99.602475")
    assert all(row.identity.species.formula == "K" for row in pressure_rows)
    for row in pressure_rows:
        experiment = result.experiments[row.experiment_id]
        assert experiment.method.is_value
        assert experiment.method.value is MethodToken.TGA
        assert experiment.locator is not None
        assert experiment.locator.page == 43
        assert experiment.locator.published_page == 27
        assert experiment.locator.section == "II.2.1"
    assert check_all_fidelity_samples_match(document, label=str(EXTRACT)) == []
    _assert_no_chapter_reprints_in_annexe_ii(document)

    figures = [
        row
        for container in document["species"].values()
        for row in container.get("context", [])
        if row.get("type") == "figure_record"
    ]
    assert len(figures) == 8
    assert all(row["digitisation"] == "deferred to a figure pass" for row in figures)
    assert all(row["values"]["numeric_points"] == [] for row in figures)


def test_georges_printed_uncertainties_migrate_with_width_and_confidence() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    migrator = migrate_one_extract(REPO_ROOT, EXTRACT, index={}, aliases={})
    migrator.finalize()
    observations = [row for row in migrator.result.observations.values() if row.source_id == SID]

    source_widths = Counter()
    for container in document["species"].values():
        for source_row in container.get("observations", []):
            values = source_row.get("values", {})
            uncertainty = source_row.get("uncertainty") or {}
            if uncertainty.get("value") is not None:
                source_widths[str(uncertainty["value"])] += 1
            for point in values.get("points", []):
                if point.get("sigma") is not None:
                    source_widths[str(point["sigma"])] += 1

    migrated_widths = Counter()
    width_rows = []
    for row in observations:
        verbatim = row.uncertainty.verbatim
        if not isinstance(verbatim, dict):
            continue
        width = verbatim.get("sigma", verbatim.get("value"))
        if width is not None:
            migrated_widths[str(width)] += 1
            width_rows.append(row)

    assert sum(source_widths.values()) == 940
    assert migrated_widths == source_widths
    assert len(width_rows) == 940
    assert all(row.uncertainty.kind.value == "printed" for row in width_rows)
    assert all(row.uncertainty.verbatim["confidence_level"] == "one_sigma" for row in width_rows)

    scalar_source = next(
        row
        for row in document["species"]["SiO2"]["observations"]
        if row.get("observation_id") == "georges_2000_annex_iii_r003_mgo"
    )
    scalar = next(
        row
        for row in observations
        if row.observation_id == f"{SID}::georges_2000_annex_iii_r003_mgo"
    )
    assert scalar.value.point == Decimal("5.77")
    assert scalar.uncertainty.kind.value == "printed"
    assert scalar.uncertainty.verbatim["value"] == "0.09"
    assert scalar.uncertainty.verbatim["value_as_published"] == "0.09"
    assert scalar.uncertainty.verbatim["confidence_level"] == "one_sigma"
    assert scalar_source["values"]["value_as_published"] == "5.77"

    point = next(
        row
        for row in observations
        if isinstance(row.uncertainty.verbatim, dict)
        and row.uncertainty.verbatim.get("parent", "").endswith(
            "::georges_2000_table_iii_3_mgo_residue_composition"
        )
        and row.value.point == Decimal("10.29")
    )
    assert point.uncertainty.kind.value == "printed"
    assert point.uncertainty.verbatim["sigma"] == "0.17"
    assert point.uncertainty.verbatim["confidence_level"] == "one_sigma"


def test_annex_iii_table_grid_is_render_pinned_and_both_mutations_fail() -> None:
    pdf = regolith_corpus_root() / "raw" / SID / f"{SID}.pdf"
    if not pdf.is_file():
        pytest.skip(f"corpus PDF unavailable: {pdf}")

    page = pdftotext_page_text(pdf, 209)
    assert "19CMS-n" in page
    assert "CS" in page and "CMS2" in page
    assert "5.77" in page

    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    _assert_annex_iii_grid(document, ANNEX_III_GRID)

    changed_grid = deepcopy(ANNEX_III_GRID)
    changed_grid["CMS2"]["SiO2"] = "999"
    with pytest.raises(AssertionError):
        _assert_annex_iii_grid(document, changed_grid)

    changed_extract = deepcopy(document)
    changed_row = next(
        row
        for row in changed_extract["species"]["SiO2"]["observations"]
        if row["observation_id"] == "georges_2000_annex_iii_r007_sio2"
    )
    changed_row["values"]["component_amount"] = "999"
    with pytest.raises(AssertionError):
        _assert_annex_iii_grid(changed_extract, ANNEX_III_GRID)

    for page_number, expected_labels in {
        79: ("Tableau", "1410°C"),
        83: ("Tableau", "1410°C"),
        203: ("Expérience",),
        204: ("Expérience",),
        205: ("Expérience",),
        206: ("Expérience",),
        208: ("ANNEXE III", "300 cc/min"),
        209: ("Expérience",),
        210: ("Expérience",),
        211: ("Expérience",),
        212: ("Expérience",),
    }.items():
        page_text = pdftotext_page_text(pdf, page_number)
        assert all(label in page_text for label in expected_labels), page_number


def test_restoring_a_georges_chapter_reprint_fails() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    _assert_no_chapter_reprints_in_annexe_ii(document)

    restored = deepcopy(document)
    chapter_point = next(
        point
        for point in restored["species"]["MgO"]["observations"][0]["values"]["points"]
        if point.get("sample_id") == "georges-2000-iii-3-r003"
    )
    reprint = deepcopy(chapter_point)
    reprint["sample_id"] = "georges-2000-annex-ii-CS-CMAS9-109.63-CMAS1-r037"
    reprint["run_id"] = "CS-CMAS9"
    reprint["duration_min"] = "109.63"
    reprint["locator"] = deepcopy(reprint["locator"])
    reprint["locator"]["table"] = "Annexe II"
    restored["species"]["MgO"]["observations"][0]["values"]["points"].append(reprint)
    with pytest.raises(AssertionError):
        _assert_no_chapter_reprints_in_annexe_ii(restored)


def _georges_residue_points(document: dict) -> list[tuple[dict, dict]]:
    return [
        (observation, point)
        for container in document["species"].values()
        for observation in container.get("observations", [])
        if observation.get("values", {}).get("quantity")
        == Quantity.RESIDUE_COMPONENT_COMPOSITION.value
        for point in observation["values"].get("points", [])
    ]


def _assert_georges_starting_inputs_match_source(document: dict) -> None:
    residue_points = _georges_residue_points(document)
    assert len(residue_points) == 380
    actual_counts = Counter(point["composition_id"] for _observation, point in residue_points)
    assert actual_counts == STARTING_COMPOSITION_COUNTS

    for _observation, point in residue_points:
        composition_id = point["composition_id"]
        conditions = point["point_conditions"]
        starting = conditions["starting_composition"]
        assert starting["state"]["tag"] == "value"
        assert starting["state"]["value"] == STARTING_COMPOSITIONS[composition_id]
        locator = starting["locator"]
        assert locator["source_sha256"] == SOURCE_SHA256
        if composition_id in {"CMAS1", "CMASK1"}:
            assert (locator["page"], locator["pdf_page_index"], locator["published_page"]) == (
                76,
                75,
                60,
            )
            assert locator["table"] == "III.1"
            assert locator["row"] == composition_id
            assert "wt%" in locator["note"]
        else:
            assert (locator["page"], locator["pdf_page_index"], locator["published_page"]) == (
                65,
                64,
                49,
            )
            assert locator["table"] == "II.6"
            assert locator["row"] == "SiO2, Al2O3, MgO, CaO"
            assert locator["column"] == "synthétique"
            assert "wt%" in locator["note"]

        mass = conditions["sample_mass_kg"]
        assert mass["state"]["tag"] == "value"
        assert mass["state"]["value"] == {
            "kind": "point",
            "point": APPROXIMATE_SAMPLE_MASS_KG,
            "approximate": True,
        }
        mass_locator = mass["locator"]
        assert mass_locator["source_sha256"] == SOURCE_SHA256
        assert (mass_locator["page"], mass_locator["pdf_page_index"], mass_locator["published_page"]) == (
            65,
            64,
            49,
        )
        assert mass_locator["section"] == "II.5.3"
        assert "about 20 mg" in mass_locator["note"]

        duration = conditions["duration_min"]
        assert duration["state"]["tag"] == "value"
        assert duration["state"]["value"] == point["duration_min"]
        assert duration["locator"]["page"] == point["locator"]["page"]

    context_rows = [
        row
        for container in document["species"].values()
        for row in container.get("context", [])
        if row.get("type") == "starting_composition_analysis"
    ]
    assert len(context_rows) == 19
    actual_cells = {}
    for row in context_rows:
        values = row["values"]
        locator = row["locator"]
        assert locator["source_sha256"] == SOURCE_SHA256
        assert locator["page"] == (76 if locator["table"] == "III.1" else 65)
        assert locator["pdf_page_index"] == locator["page"] - 1
        if values["component_as_printed"] == "NBO/T":
            assert values["value_as_printed"] == (
                "0.63" if values["composition_id_as_printed"] == "CMAS1" else "0.84"
            )
            assert locator["table"] == "III.1"
            continue
        analysis = values.get("analysis_as_printed", "measured")
        key = (
            values["composition_id_as_printed"],
            analysis,
            values["component_as_printed"],
        )
        actual_cells[key] = values["value_as_printed"]
        assert values["basis_as_printed"] == "wt%"
        if locator["table"] == "III.1":
            assert locator["row"] == values["composition_id_as_printed"]
            assert locator["column"] == values["component_as_printed"]
        else:
            assert locator["table"] == "II.6"
            assert locator["row"] == values["component_as_printed"]
            assert locator["column"] == analysis

    expected_cells = {
        (composition_id, "measured", component): value
        for (composition_id, component), value in TABLE_III_1_STARTING_CELLS.items()
    }
    expected_cells.update(
        {
            ("CS", "théorique", component): value
            for component, value in CS_THEORETICAL_STARTING_CELLS.items()
        }
    )
    expected_cells.update(
        {
            ("CS", "synthétique", component): value
            for component, value in CS_SYNTHETIC_STARTING_CELLS.items()
        }
    )
    assert actual_cells == expected_cells


def test_georges_starting_compositions_mass_and_durations_are_pinned_with_mutations() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    _assert_georges_starting_inputs_match_source(document)

    changed_start = deepcopy(document)
    residue_points = _georges_residue_points(changed_start)
    residue_points[0][1]["point_conditions"]["starting_composition"]["state"]["value"][
        "MgO"
    ] = "999"
    with pytest.raises(AssertionError):
        _assert_georges_starting_inputs_match_source(changed_start)

    changed_mass = deepcopy(document)
    _georges_residue_points(changed_mass)[0][1]["point_conditions"]["sample_mass_kg"][
        "state"
    ]["value"]["point"] = "0.000021"
    with pytest.raises(AssertionError):
        _assert_georges_starting_inputs_match_source(changed_mass)

    changed_duration = deepcopy(document)
    _georges_residue_points(changed_duration)[0][1]["point_conditions"]["duration_min"][
        "state"
    ]["value"] = "999"
    with pytest.raises(AssertionError):
        _assert_georges_starting_inputs_match_source(changed_duration)

    changed_analysis = deepcopy(document)
    synthetic_sio2 = next(
        row
        for row in changed_analysis["species"]["SiO2"]["context"]
        if row.get("observation_id") == "georges_2000_table_ii_6_cs_synthetic_sio2"
    )
    synthetic_sio2["values"]["value_as_printed"] = "999"
    with pytest.raises(AssertionError):
        _assert_georges_starting_inputs_match_source(changed_analysis)


def test_georges_starting_compositions_mass_and_durations_reach_all_residue_observations() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    _assert_georges_starting_inputs_match_source(document)
    migrator = migrate_one_extract(REPO_ROOT, EXTRACT, index={}, aliases={})
    migrator.finalize()
    migrated = [
        observation
        for observation in migrator.result.observations.values()
        if observation.source_id == SID
        and observation.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    ]
    assert len(migrated) == 380
    expected_maps = {
        composition_id: {formula: Decimal(amount) for formula, amount in composition.items()}
        for composition_id, composition in STARTING_COMPOSITIONS.items()
    }
    expected_map_counts = Counter()
    for composition_id, count in STARTING_COMPOSITION_COUNTS.items():
        expected_map_counts[tuple(sorted(expected_maps[composition_id].items()))] += count
    actual_map_counts = Counter()
    for observation in migrated:
        conditions = observation.point_conditions or {}
        starting = conditions["starting_composition"]
        assert starting.state.is_value
        assert starting.locator is not None
        actual_start = dict(starting.state.value.items())
        actual_map_counts[tuple(sorted(actual_start.items()))] += 1

        mass = conditions["sample_mass_kg"]
        assert mass.state.is_value
        assert mass.locator is not None
        assert mass.state.value.kind is ValueKind.POINT
        assert mass.state.value.point == Decimal(APPROXIMATE_SAMPLE_MASS_KG)
        assert mass.state.value.approximate is True

        duration = conditions["duration_min"]
        assert duration.state.is_value
        assert duration.locator is not None
    assert actual_map_counts == expected_map_counts
