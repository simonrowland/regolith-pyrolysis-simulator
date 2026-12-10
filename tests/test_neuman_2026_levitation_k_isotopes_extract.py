from __future__ import annotations

import copy
import re
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from tests.helpers.corpus_paths import regolith_corpus_root
from simulator.battery.enums import Quantity
from simulator.battery.migrate import Migrator, REPO_ROOT, source_files_for
from tests.literature_extract_test_helpers import (
    assert_no_unavailable_observation_values,
    iter_locators,
)


SID = "neuman-2026-levitation-k-isotopes"
EXTRACT = REPO_ROOT / f"data/literature/extracts/{SID}.yaml"
CORPUS_ROOT = regolith_corpus_root()
PDF = CORPUS_ROOT / "raw" / SID / f"{SID}.pdf"
SOURCE_PATH = f"raw/{SID}/{SID}.pdf"
SOURCE_SHA256 = "02e602b38a470d2e8b1db0d357817dabeacfbe2a9a4a341b4c451d98715b4c75"
TRACE_PIN_ARTIFACT = f"tables/{SID}/starting-composition-pins.csv"
TRACE_PIN_SHA256 = "ffe7185db68c1326196606bd558befaf0f33760097fac8c49abcbfc8025506a3"

if str(REPO_ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tools"))

import validate_literature_extracts as validator  # noqa: E402


# Independent transcription of the run rows from 600 dpi renders of physical
# PDF pages 3–4 and 6–7. Each tuple joins printed conditions and measurements
# to the same sample id across the main tables.
TABLE_RENDER = (
    {
        "table": "1",
        "sample": "3–5",
        "temperature_C": "2000",
        "duration_s": "100",
        "fO2_target": "IW − 1",
        "gas_mix_1_pct": "1.53",
        "gas_mix_2_pct": "98.47",
        "flow_rate_cm3_min": "374",
        "delta41K_permil": "6.41",
        "n": "8",
        "two_se_permil": "0.10",
        "Delta41K_permil": "6.89",
        "K2O_wt_pct": "0.484",
        "Cu_ppm": "0.105",
    },
    {
        "table": "2",
        "sample": "5–10",
        "temperature_C": "2046",
        "duration_s": "100",
        "fO2_target": "IW − 1",
        "gas_mix_1_pct": "1.53",
        "gas_mix_2_pct": "98.47",
        "flow_rate_cm3_min": "375",
        "delta41K_permil": "2.21",
        "n": "9",
        "two_se_permil": "0.05",
        "Delta41K_permil": "2.66",
        "K2O_wt_pct": "2.85",
        "Cu_ppm": "0.415",
    },
)

STARTING_TRACE_PPM = {
    "neuman-2026-basalt-levitation-evaporation": {
        "Li": "8.83",
        "Be": "0.872",
        "P": "1671",
        "V": "254",
        "Co": "49.6",
        "Ni": "202",
        "Cu": "45.2",
        "Zn": "116",
        "Ga": "20.8",
        "Rb": "27.3",
        "Sr": "719",
        "Y": "20.9",
        "Zr": "177",
        "Nb": "40.6",
        "Cs": "0.325",
        "Ba": "621",
        "La": "26.9",
        "Ce": "76.6",
        "Pr": "6.70",
        "Nd": "28.0",
        "Sm": "5.79",
        "Eu": "1.96",
        "Gd": "5.65",
        "Tb": "0.799",
        "Dy": "4.42",
        "Ho": "0.803",
        "Er": "2.10",
        "Tm": "0.299",
        "Yb": "1.72",
        "Lu": "0.246",
        "Hf": "3.62",
        "Ta": "2.07",
        "Pb": "2.92",
        "Th": "3.15",
        "U": "0.894",
    },
    "neuman-2026-loess-levitation-evaporation": {
        "Li": "66.5",
        "Be": "2.01",
        "P": "497",
        "V": "125",
        "Co": "16.1",
        "Ni": "46.2",
        "Cu": "193",
        "Zn": "85.6",
        "Ga": "23.5",
        "Rb": "117",
        "Sr": "152",
        "Y": "31.4",
        "Zr": "207",
        "Nb": "14.6",
        "Cs": "8.47",
        "Ba": "832",
        "La": "40.7",
        "Ce": "117.6",
        "Pr": "9.59",
        "Nd": "36.5",
        "Sm": "7.11",
        "Eu": "1.43",
        "Gd": "6.74",
        "Tb": "1.01",
        "Dy": "5.88",
        "Ho": "1.17",
        "Er": "3.39",
        "Tm": "0.538",
        "Yb": "3.30",
        "Lu": "0.484",
        "Hf": "4.77",
        "Ta": "1.16",
        "Pb": "36.6",
        "Th": "16.0",
        "U": "2.93",
    },
}


def _document() -> dict:
    return yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))


def _source_observations(document: dict) -> dict[str, tuple[str, dict]]:
    return {
        observation["observation_id"]: (formula, observation)
        for formula, block in document["species"].items()
        for observation in block.get("observations", [])
    }


def _series_row(document: dict, observation_id: str, sample: str) -> dict:
    observation = _source_observations(document)[observation_id][1]
    return next(
        point
        for point in observation["values"]["series"]
        if point.get("sample_id") == sample
    )


def _printed_condition(point: dict, key: str) -> str:
    return str(point["point_conditions"][key]["state"]["value"])


def _render_grid(document: dict) -> tuple[dict, ...]:
    grid = []
    for expected in TABLE_RENDER:
        table = expected["table"]
        sample = expected["sample"]
        material = "basalt" if table == "1" else "loess"
        delta = _series_row(
            document,
            f"neuman_2026_table_{table}_{material}_delta41k_nist_srm_3141a",
            sample,
        )
        reduced = _series_row(
            document,
            f"neuman_2026_table_{table}_{material}_delta41k_relative_to_starting",
            sample,
        )
        oxide = _series_row(
            document,
            f"neuman_2026_table_{table}_{material}_residue_oxide_composition",
            sample,
        )
        copper = _series_row(
            document,
            f"neuman_2026_table_{table}_{material}_cu_residue_ppm",
            sample,
        )
        grid.append(
            {
                "table": table,
                "sample": sample,
                "temperature_C": str(delta["T_C"]),
                "duration_s": str(delta["duration_s"]),
                "fO2_target": _printed_condition(delta, "fO2_control"),
                "gas_mix_1_pct": str(oxide["gas1"]),
                "gas_mix_2_pct": str(oxide["gas2"]),
                "flow_rate_cm3_min": _printed_condition(
                    delta, "gas_flow_rate_cm3_min"
                ),
                "delta41K_permil": str(
                    delta["isotope_delta_delta41K_NIST_SRM_3141a_permil"]
                ),
                "n": str(delta["n"]),
                "two_se_permil": str(delta["two_se_permil"]),
                "Delta41K_permil": str(
                    reduced["isotope_delta_Delta41K_sample_minus_starting_permil"]
                ),
                "K2O_wt_pct": str(oxide["K2O_wt_pct"]),
                "Cu_ppm": str(copper["residue_ppm"]),
            }
        )
    return tuple(grid)


def _expected_species_rows(document: dict) -> Counter:
    expected = Counter()
    for container, block in document["species"].items():
        for observation in block.get("observations", []):
            values = observation.get("values", {})
            if not isinstance(values, dict):
                continue
            for point in values.get("series", []):
                sample = point.get("sample_id")
                if sample is None:
                    continue
                if values.get("quantity") == Quantity.RESIDUE_COMPONENT_COMPOSITION.value:
                    components = [
                        field.removesuffix("_wt_pct")
                        for field in point
                        if field.endswith("_wt_pct")
                    ]
                    if components:
                        expected.update(
                            (observation["observation_id"], sample, formula)
                            for formula in components
                        )
                    elif "residue_ppm" in point:
                        expected[(
                            observation["observation_id"],
                            sample,
                            values.get("formula", container),
                        )] += 1
                else:
                    expected[(
                        observation["observation_id"],
                        sample,
                        values.get("formula", container),
                    )] += 1
    return expected


def _index_row() -> dict:
    return {
        "source_id": SID,
        "pdf_path": SOURCE_PATH,
        "pdf_sha256": SOURCE_SHA256,
        "corpus": {
            "raw": {
                "path": SOURCE_PATH,
                "present": True,
                "sha256": SOURCE_SHA256,
            },
            "tables": {
                "path": f"tables/{SID}",
                "exists": True,
                "file_count": 3,
            },
            "commit": "f63ace28d3a18987c0d5443c578a5e698655bfdc",
        },
    }


def _migrate(document: dict):
    migrator = Migrator(root=REPO_ROOT, index={SID: _index_row()}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    assert migrator.result.validation is not None
    assert not migrator.result.validation.hard_issues
    assert not migrator.result.registry_issues
    rows = [
        row
        for row in migrator.result.observations.values()
        if row.source_id == SID
    ]
    return rows


def test_render_grid_and_both_cell_mutations_are_detected() -> None:
    document = _document()
    actual = _render_grid(document)
    assert actual == TABLE_RENDER

    changed_render = copy.deepcopy(TABLE_RENDER)
    changed_render[0]["K2O_wt_pct"] = "0.485"
    with pytest.raises(AssertionError):
        assert actual == changed_render

    changed_extract = copy.deepcopy(document)
    row = _series_row(
        changed_extract,
        "neuman_2026_table_1_basalt_residue_oxide_composition",
        "3–5",
    )
    row["K2O_wt_pct"] = "0.485"
    with pytest.raises(AssertionError):
        assert _render_grid(changed_extract) == TABLE_RENDER


def test_starting_trace_maps_match_the_page_images_and_link_to_each_series() -> None:
    document = _document()

    def assert_start_maps_match(
        source: dict,
        expected_maps: dict[str, dict[str, str]] = STARTING_TRACE_PPM,
    ) -> None:
        by_id = {item["experiment_id"]: item for item in source["experiments"]}
        for experiment_id, expected in expected_maps.items():
            sample = by_id[experiment_id]["sample"]
            oxides = sample["printed_composition"]
            trace = sample["printed_trace_composition_ppm"]
            assert trace["state"]["value"] == expected
            table = "1" if "basalt" in experiment_id else "2"
            starting_row = (
                "Ortenberg Basalt Fused Beads Average (starting composition)"
                if "basalt" in experiment_id
                else "Chinese Loess Fused Beads Average (starting composition)"
            )
            physical_page = 3 if table == "1" else 6
            for located in (oxides, trace):
                assert located["locator"]["source_path"] == SOURCE_PATH
                assert located["locator"]["source_sha256"] == SOURCE_SHA256
                assert located["locator"]["table"] == table
                assert located["locator"]["row"] == starting_row
                assert located["locator"]["page"] == physical_page

    assert_start_maps_match(document)

    expected_pins = {
        (
            "species.SiO2.observations[neuman_2026_table_1_basalt_residue_oxide_"
            "composition].values.series[24].K2O_wt_pct"
        ): ("0.484", "2-2"),
        (
            "species.Cu.observations[neuman_2026_table_2_loess_cu_residue_ppm]."
            "values.series[13].residue_ppm"
        ): ("0.415", "3-3"),
        (
            "species.K.observations[neuman_2026_table_1_basalt_delta41k_nist_"
            "srm_3141a].values.series[24].isotope_delta_delta41K_NIST_SRM_3141a_"
            "permil"
        ): ("6.41", "4-4"),
        "experiments[0].sample.printed_trace_composition_ppm.state.value.Cu": (
            "45.2",
            "5-5",
        ),
        "experiments[1].sample.printed_trace_composition_ppm.state.value.Cu": (
            "193",
            "6-6",
        ),
    }
    pins = {sample["path"]: sample for sample in document["fidelity_samples"]}
    assert set(pins) == set(expected_pins)
    for path, (value, line_range) in expected_pins.items():
        sample = pins[path]
        assert sample["value"] == value
        assert sample["reviewed_by"] == "Codex"
        assert sample["reviewed_on"] == "2026-12-10"
        assert sample["locator"]["source_path"] == TRACE_PIN_ARTIFACT
        assert sample["locator"]["source_sha256"] == TRACE_PIN_SHA256
        assert sample["locator"]["line_range"] == line_range

    linked_trace_observations = [
        observation
        for block in document["species"].values()
        for observation in block.get("observations", [])
        if observation.get("experiment") in STARTING_TRACE_PPM
        and observation.get("values", {}).get("quantity")
        == Quantity.RESIDUE_COMPONENT_COMPOSITION.value
        and observation.get("units") == "ppm"
    ]
    assert len(linked_trace_observations) == 70
    assert sum(
        len(observation["values"]["series"])
        for observation in linked_trace_observations
    ) == 1680
    for observation in linked_trace_observations:
        experiment_id = observation["experiment"]
        assert observation["values"]["formula"] in STARTING_TRACE_PPM[experiment_id]

    yield_observations = [
        observation
        for block in document["species"].values()
        for observation in block.get("observations", [])
        if observation["observation_id"].startswith(
            "neuman_2026_supplementary_table_s1_"
        )
        and observation["observation_id"].endswith("_mass_loss_fraction")
    ]
    assert len(yield_observations) == 2
    assert sum(
        len(observation["values"]["points"]) for observation in yield_observations
    ) == 49
    assert {
        observation["experiment"] for observation in yield_observations
    } == set(STARTING_TRACE_PPM)

    changed_expected = copy.deepcopy(STARTING_TRACE_PPM)
    changed_expected["neuman-2026-basalt-levitation-evaporation"]["Cu"] = "45.3"
    with pytest.raises(AssertionError):
        assert_start_maps_match(document, changed_expected)

    changed_extract = copy.deepcopy(document)
    changed_experiment = next(
        experiment
        for experiment in changed_extract["experiments"]
        if experiment["experiment_id"]
        == "neuman-2026-basalt-levitation-evaporation"
    )
    changed_experiment["sample"]["printed_trace_composition_ppm"]["state"][
        "value"
    ]["Cu"] = "45.3"
    with pytest.raises(AssertionError):
        assert_start_maps_match(changed_extract)


def test_printed_loss_summaries_and_registered_supplement_context_are_preserved() -> None:
    document = _document()
    assert "supporting_material" not in document["source"]
    assert document["source"]["supporting_material_sha256"] == (
        "0f745b41c8f76c6b5c77ba7c44275d59f5a910f4e1f236a93c10632c4358720e"
    )
    contexts = {
        observation["observation_id"]: observation
        for block in document["species"].values()
        for observation in block.get("context", [])
    }

    expected_rows = {
        "neuman_2026_main_text_basalt_loss_summaries_p54": [
            ("3–5", "K", "~75% of the initial K"),
            ("3–5", "Cu", "99.8%"),
            ("3–5", "Zn", "94%"),
            ("1–5", "K", "45%"),
            ("2–5", "K", "59%"),
            (None, "Rb", "up to 88%"),
            (None, "Na", "up to 74%"),
            (None, "Ga", "up to 40%"),
            ("4–2", "K", "29%"),
            ("3–4", "K", "56%"),
        ],
        "neuman_2026_main_text_basalt_loss_summaries_p56": [
            ("4–2", "Cu", "97%"),
            ("4–2", "Zn", "94%"),
            ("4–2", "Rb", "42%"),
            ("4–2", "Na", "27%"),
            ("4–2", "Ga", "9.2%"),
        ],
        "neuman_2026_main_text_loess_loss_summaries_p58": [
            ("5–10", "K", "32%"),
            (None, "Zn", "up to 85%"),
            ("5–10", "Cu", "nearly all of the Cu was lost in the most extreme case"),
        ],
    }
    for observation_id, expected in expected_rows.items():
        observation = contexts[observation_id]
        assert observation["type"] == "printed_data_context"
        assert observation["values"]["candidate_tokens"] == [
            "mass_loss_fraction",
            "residue_component_composition",
        ]
        assert [
            (
                row.get("sample_id"),
                row["element"],
                row["loss_as_printed"],
            )
            for row in observation["values"]["rows"]
        ] == expected

    supplement = contexts["neuman_2026_supplementary_table_s1_mass_loss_inputs"]
    assert supplement["type"] == "printed_data_context"
    reason = supplement["values"]["reason"]
    assert "inputs to the measured_reduced mass-loss rows" in reason
    assert "K evaporation number, J and timescales are model-derived and remain context" in reason
    assert len(supplement["values"]["rows"]) == 49

    assert all(
        "starting_weight_g_as_printed" in row
        and "ending_weight_g_as_printed" in row
        for row in supplement["values"]["rows"]
    )


def test_derived_supplementary_mass_loss_rows_migrate_and_pin_values() -> None:
    # INDEX is assembled once per offer; inject this builder-shaped source row.
    index_row = _index_row()
    table_asset = next(
        asset
        for asset in source_files_for(SID, index_row).files
        if asset.asset_id == f"tables:{SID}"
    )
    pdf_asset = next(
        asset
        for asset in source_files_for(SID, index_row).files
        if asset.asset_id == f"pdf:{SID}"
    )
    assert pdf_asset.role.name == "PDF"
    assert table_asset.role.name == "TABLE_CSV"
    assert table_asset.path == f"tables/{SID}"

    document = _document()
    rows = _migrate(document)
    mass_loss = [
        row
        for row in rows
        if row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.MASS_LOSS_FRACTION
        and "neuman_2026_supplementary_table_s1_" in row.observation_id
    ]
    assert len(mass_loss) == 49
    assert all(row.value.kind.value == "point" for row in mass_loss)
    assert all(row.evidence.class_.value.value == "measured_reduced" for row in mass_loss)
    assert all(row.derived_from == (f"tables:{SID}",) for row in mass_loss)
    assert all(row.identity.temperature_K.is_value for row in mass_loss)
    assert all(row.point_conditions for row in mass_loss)
    derived_points = [
        point
        for observation_id, (_, observation) in _source_observations(document).items()
        if observation_id.startswith("neuman_2026_supplementary_table_s1_")
        and observation_id.endswith("mass_loss_fraction")
        for point in observation["values"]["points"]
    ]
    assert len(derived_points) == 49
    assert all(
        {"starting_weight_g_as_printed", "ending_weight_g_as_printed"}
        <= point.get("derivation_parameters", {}).keys()
        for point in derived_points
    )
    assert all(
        row.point_conditions["duration_s"].state.is_value
        and row.point_conditions["duration_s"].locator is not None
        for row in mass_loss
    )

    pinned = {
        "1-2": "0.023500309215",
        "1-4": "0.171612903226",
        "3-5": "0.053664166186",
    }
    sample_1_2 = next(
        point
        for point in _source_observations(document)[
            "neuman_2026_supplementary_table_s1_basalt_mass_loss_fraction"
        ][1]["values"]["points"]
        if point["sample_id"] == "1-2"
    )
    assert sample_1_2["derivation_parameters"] == {
        "starting_weight_g_as_printed": "0.01617",
        "ending_weight_g_as_printed": "0.01579",
    }

    def pinned_values(observations):
        return {
            row.locator.note.split("CSV row ", 1)[1].split(";", 1)[0]: str(
                row.value.point
            )
            for row in observations
            if row.locator.note
            and "CSV row " in row.locator.note
            and row.locator.note.split("CSV row ", 1)[1].split(";", 1)[0]
            in pinned
        }

    actual = pinned_values(mass_loss)
    assert actual == pinned

    target = next(
        row
        for row in mass_loss
        if row.locator.note and "CSV row 1-2;" in row.locator.note
    )
    mutated_value = replace(target.value, point=Decimal("0.023500309216"))
    mutated_row = replace(target, value=mutated_value)
    mutated_rows = [mutated_row if row is target else row for row in mass_loss]
    mutated = pinned_values(mutated_rows)
    with pytest.raises(AssertionError):
        assert mutated == pinned


def test_isolated_migration_preserves_species_and_run_conditions() -> None:
    document = _document()
    source = _source_observations(document)
    rows = _migrate(document)
    assert len(rows) == 2307
    assert_no_unavailable_observation_values(rows)
    assert sum(
        row.identity.quantity.value is Quantity.MASS_LOSS_FRACTION for row in rows
    ) == 49

    actual_species_rows = Counter()
    without_sample = []
    for row in rows:
        if (
            row.identity.quantity.is_value
            and row.identity.quantity.value is Quantity.MASS_LOSS_FRACTION
            and "neuman_2026_supplementary_table_s1_" in row.observation_id
        ):
            continue
        parts = row.observation_id.split("::", 2)
        source_id = parts[1]
        container, observation = source[source_id]
        sample_match = re.search(r":row=(.*?):h=", row.observation_id)
        if sample_match and "series" in observation.get("values", {}):
            actual_species_rows[(
                source_id,
                sample_match.group(1),
                row.identity.species.formula,
            )] += 1
            assert row.identity.temperature_K.is_value
            assert row.point_conditions is not None
            for key in (
                "temperature_K",
                "duration_s",
                "fO2_control",
                "atmosphere",
                "composition",
            ):
                condition = row.point_conditions[key]
                assert condition.state.is_value
                assert condition.locator is not None
            assert row.point_conditions["temperature_K"].locator.page > 0
            assert (
                row.point_conditions["temperature_K"].locator.page
                == row.point_conditions["temperature_K"].locator.pdf_page_index + 1
            )
        else:
            without_sample.append(row)
            assert row.identity.species.formula == observation.get("values", {}).get(
                "formula", container
            )

    assert actual_species_rows == _expected_species_rows(document)
    assert len(without_sample) == 2  # The two measured starting-material isotope baselines.
    assert all(row.identity.species.formula == "K" for row in without_sample)
    assert all(row.point_conditions is None for row in without_sample)


def test_per_file_validator_accepts_extract() -> None:
    errors = validator.validate_extract_document(
        _document(),
        path=EXTRACT,
        expected_source_id=SID,
        pre_policy_ids=set(),
        check_fidelity_match=True,
    )
    assert not errors


@pytest.mark.skipif(not PDF.is_file(), reason="regolith-corpus source PDF is absent")
def test_locator_pages_match_the_source_pdf() -> None:
    document = _document()
    page_text: dict[int, str] = {}
    for locator in iter_locators(document):
        if "page" not in locator:
            continue
        page = int(locator["page"])
        assert int(locator["pdf_page_index"]) == page - 1
        if page not in page_text:
            result = subprocess.run(
                ["pdftotext", "-f", str(page), "-l", str(page), "-layout", str(PDF), "-"],
                check=True,
                capture_output=True,
                text=True,
            )
            page_text[page] = result.stdout
        text = page_text[page]
        assert text.strip()
        table = locator.get("table")
        if table and not locator.get("source_path"):
            assert f"Table {table}" in text
        elif table and table in {"S1", "S2"}:
            assert f"Supplementary Table {table}" in text
        figure = locator.get("figure")
        if figure and str(figure).startswith("S"):
            cited_range = "Supplementary Figs. S1-S11" if page == 5 else "Supplementary Fig. S12"
            assert cited_range in text
        elif figure:
            assert f"Fig. {figure}" in text
