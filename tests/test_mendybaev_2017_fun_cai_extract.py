from __future__ import annotations

import re
import subprocess
import unicodedata
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import yaml

from simulator.battery.enums import MethodToken, ValueKind
from simulator.battery.migrate import Migrator, wt_pct_to_mole_fraction


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/mendybaev-2017-fun-cai-lab-evaporation.yaml"
PAGE_TEXT_FIXTURE = ROOT / "tests/fixtures/mendybaev_2017_quoted_page_text.txt"
BASE_SHA = "0ef47e3c09508b4b7a04e2fa09ac8098f77fafca"
RELATIVE_EXTRACT = EXTRACT.relative_to(ROOT).as_posix()
TABLE_CROP = "a7bd76c6c476da0c562bb96e7fc97667c454c5303159bad4e13354edc2c472eb"
METHOD_CROP = "26253f728d4c3129884f6b645a4c7706d5398a7c5b0470f99c256d81c04bb414"
PROCEDURE_CROP = "ca4ba15981e79027cb147b9668ce50aba2647241d9ca2cf801286aedc2f29ee0"
PHASE_CROP = "fdef9478f2b20203d12fc98eb0495641a3cf6c7e86e9fc4fe065870deea9df07"
STARTING_QUOTE = (
    "The starting material containing 37.9 wt% MgO, 11.6 wt% Al2O3, "
    "42.9 wt% SiO2 and 7.6 wt% CaO was evaporated in vacuum "
    "(<10^-9 bars) at 1900°C."
)
LOOP_QUOTE = (
    "Individual evaporation experiments were conducted on samples with "
    "25–40 mg of the mixture loaded onto 2.5 mm diameter iridium wire loops."
)
PRETREATMENT_QUOTE = (
    "After the mixture was dried at room temperature, it was placed into a "
    "platinum crucible that was heated to 1000°C for ~10 h to drive off CO2 "
    "from the calcium carbonate."
)
FURNACE_QUOTE = (
    "The vacuum evaporation experiments were run in a high-temperature "
    "high-vacuum furnace at the University of Chicago (see Hashimoto, 1990 "
    "for the furnace details)."
)
PUMP_DOWN_QUOTE = (
    "After the sample was placed into the furnace at room temperature, it "
    "was pumped down to about 10^-7 bars, and the temperature was then "
    "raised to 1400°C at 20°C/min."
)
COMPOSITION_ROLE_QUOTE = (
    "The evaporation residue was removed from a cold furnace and broken into "
    "several pieces for separate chemical and isotopic analysis."
)
PHASE_QUOTE = (
    "The fact that the experimental temperature was above the melting "
    "temperature of forsterite (1890°C) and that forsterite was observed "
    "even in “zero-time” run residues (i.e., when the sample was quenched "
    "immediately after the furnace temperature reached 1900°C) indicates "
    "that forsterite is a product of the relatively slow quenching "
    "(~1000°C/min) of the molten Mg2SiO4-rich droplets rather than "
    "crystallization during the high-temperature phase of the experiments."
)
RUN_DURATIONS_MIN = {
    "func-5": "0",
    "func-10": "5",
    "func-1": "15",
    "func-9": "20",
    "func-3": "30",
    "func-7": "35",
    "func-8": "40",
    "func-4": "45",
    "func-6": "55",
}


def _load_green_document() -> dict:
    result = subprocess.run(
        ["git", "show", f"{BASE_SHA}:{RELATIVE_EXTRACT}"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return yaml.safe_load(result.stdout)


def _measurement_cells(document: dict) -> dict[str, dict]:
    result = {}
    for observation in document["species"]["FUNC"]["observations"]:
        run_id = observation.get("experiment")
        if run_id not in RUN_DURATIONS_MIN:
            continue
        rows = []
        for raw_row in observation["values"].get("series", []):
            row = deepcopy(raw_row)
            row.pop("locator", None)
            row.pop("point_conditions", None)
            if run_id == "func-5":
                row.pop("composition_wt_pct", None)
            if isinstance(row.get("table2"), dict):
                row["table2"].pop("locator", None)
            rows.append(row)
        result[run_id] = {"T_C": observation.get("T_C"), "series": rows}
    return result


def _page_texts() -> dict[int, str]:
    pages: dict[int, list[str]] = {}
    page_index = None
    lines: list[str] = []
    for line in PAGE_TEXT_FIXTURE.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"@@PDF_PAGE_INDEX=(\d+)@@", line)
        if match:
            if page_index is not None:
                pages[page_index] = lines
            page_index = int(match.group(1))
            lines = []
        elif page_index is not None:
            lines.append(line)
    if page_index is not None:
        pages[page_index] = lines
    return {index: "\n".join(text) for index, text in pages.items()}


def _citation_words(text: str) -> list[str]:
    glyph_normalized = text.replace("º", "°").replace("˚", "°")
    # Bracketed blank-cell labels in table-row quote fields are editorial.
    unannotated = re.sub(r"\[[^\]]*\]", " ", glyph_normalized)
    normalized = unicodedata.normalize("NFKC", unannotated).casefold()
    return re.findall(r"[^\W\d_]+|\d+", normalized)


def _words_appear_in_order(quote: str, page_text: str) -> bool:
    page_words = _citation_words(page_text)
    quote_words = _citation_words(quote)
    page_index = 0
    # pdftotext can split a word at a layout boundary, as in "compositio ns".
    for quote_word in quote_words:
        matched_end = None
        for start in range(page_index, len(page_words)):
            combined = ""
            for end in range(start, len(page_words)):
                combined += page_words[end]
                if combined == quote_word:
                    matched_end = end + 1
                    break
                if not quote_word.startswith(combined):
                    break
            if matched_end is not None:
                break
        if matched_end is None:
            return False
        page_index = matched_end
    return bool(quote_words)


def _words_appear_across_page_boundary(
    quote: str, first_page_text: str, second_page_text: str
) -> bool:
    quote_words = _citation_words(quote)
    return any(
        _words_appear_in_order(" ".join(quote_words[:split]), first_page_text)
        and _words_appear_in_order(" ".join(quote_words[split:]), second_page_text)
        for split in range(1, len(quote_words))
    )


def _quoted_locator_texts(value: object, path: tuple[str, ...] = ()):
    if isinstance(value, list):
        for index, child in enumerate(value):
            yield from _quoted_locator_texts(child, path + (str(index),))
        return
    if not isinstance(value, dict):
        return

    locator = value.get("locator")
    if isinstance(locator, dict):
        if locator.get("quote"):
            yield locator, locator["quote"], path + ("locator.quote",)
        if locator.get("paragraph"):
            yield locator, locator["paragraph"], path + ("locator.paragraph",)
        quote = value.get("quote")
        # uncertainty.quote is a curator summary, not verbatim source text.
        if isinstance(quote, str) and path[-1:] != ("uncertainty",):
            yield locator, quote, path + ("quote",)

    for key, child in value.items():
        if key.endswith("_locator") and isinstance(child, dict):
            if child.get("quote"):
                yield child, child["quote"], path + (key, "quote")
            if child.get("paragraph"):
                yield child, child["paragraph"], path + (key, "paragraph")
        if key.endswith("_quote") and isinstance(child, str):
            stem = key.removesuffix("_quote")
            paired_locator = value.get(f"{stem}_section_locator")
            if not isinstance(paired_locator, dict):
                paired_locator = value.get(f"{stem}_locator")
            if isinstance(paired_locator, dict):
                yield paired_locator, child, path + (key,)

    for key, child in value.items():
        yield from _quoted_locator_texts(child, path + (key,))


def test_mendybaev_quoted_locators_match_cited_page_text() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    page_texts = _page_texts()
    checked = 0

    for locator, quote, path in _quoted_locator_texts(document):
        page_index = locator["pdf_page_index"]
        assert page_index in page_texts, (path, page_index)
        page_match = _words_appear_in_order(quote, page_texts[page_index])
        next_page_match = (
            _words_appear_across_page_boundary(
                quote, page_texts[page_index], page_texts[page_index + 1]
            )
            if page_index + 1 in page_texts
            else False
        )
        assert page_match or next_page_match, (
            path,
            page_index,
            quote,
        )
        checked += 1

    assert checked > 0


def test_mendybaev_gamma_locator_requires_quote_on_cited_pages() -> None:
    quote = "γSiO / γMg = 2.1 which was the value used in Fig. 3"
    page_texts = _page_texts()

    assert _words_appear_across_page_boundary(quote, page_texts[19], page_texts[20])
    assert not _words_appear_in_order(quote, page_texts[20])
    assert not _words_appear_across_page_boundary(quote, page_texts[7], page_texts[8])


def test_mendybaev_func5_residue_composition_uses_its_table1_row() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    observations = {
        row.get("experiment"): row
        for row in document["species"]["FUNC"]["observations"]
        if row.get("experiment") in RUN_DURATIONS_MIN
    }
    starting_recipe = {
        "MgO": "37.9",
        "Al2O3": "11.6",
        "SiO2": "42.9",
        "CaO": "7.6",
    }
    func5_residue = {
        "MgO": 34.09,
        "Al2O3": 13.93,
        "SiO2": 42.93,
        "CaO": 9.05,
    }

    func5_row = observations["func-5"]["values"]["series"][0]
    assert func5_row["composition_wt_pct"] == func5_residue
    assert func5_row["composition_wt_pct_2sigma"] == {
        "MgO": 0.1,
        "Al2O3": 0.08,
        "SiO2": 0.05,
        "CaO": 0.05,
    }
    assert func5_row["SiO2_over_Al2O3"] == 3.08
    assert func5_row["MgO_over_Al2O3"] == 2.45
    for run_id in RUN_DURATIONS_MIN:
        if run_id == "func-5":
            continue
        composition = observations[run_id]["values"]["series"][0][
            "composition_wt_pct"
        ]
        assert any(
            str(composition[oxide]) != value
            for oxide, value in starting_recipe.items()
        )


def test_mendybaev_run_inputs_are_located_and_measurements_match_green() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    green = _load_green_document()
    experiments = {row["experiment_id"]: row for row in document["experiments"]}
    assert set(experiments) == {"func-evaporation-series", *RUN_DURATIONS_MIN}
    assert _measurement_cells(document) == _measurement_cells(green)

    series_experiment = experiments["func-evaporation-series"]
    assert series_experiment["method"] == "langmuir_free_evaporation"
    assert series_experiment["locator"]["quote"] == STARTING_QUOTE
    assert series_experiment["locator"]["pdf_page_index"] == 7
    assert series_experiment["locator"]["image_crop_sha256"] == METHOD_CROP
    bench = document["benches"][0]
    assert bench["identity"]["ref"]["locator"]["pdf_page_index"] == 8
    assert bench["apparatus_family"]["locator"]["quote"] == FURNACE_QUOTE
    assert bench["apparatus_family"]["locator"]["pdf_page_index"] == 8
    assert bench["method"]["locator"]["quote"] == FURNACE_QUOTE
    assert bench["method"]["locator"]["pdf_page_index"] == 8
    assert bench["geometry"]["locator"]["quote"] == FURNACE_QUOTE
    assert bench["geometry"]["locator"]["pdf_page_index"] == 8
    assert bench["heating_method"]["locator"]["quote"] == (
        "An experiment was ended by cutting the power to the heating elements "
        "(see Mendybaev et al., 2013a for the details)."
    )
    assert bench["heating_method"]["locator"]["pdf_page_index"] == 8
    assert bench["detector"]["locator"]["pdf_page_index"] == 9
    assert all(
        sample["locator"]["pdf_page_index"] == 38
        for sample in document["fidelity_samples"]
    )

    raw_by_run = {}
    for observation in document["species"]["FUNC"]["observations"]:
        run_id = observation.get("experiment")
        if run_id in RUN_DURATIONS_MIN:
            raw_by_run[run_id] = observation
    assert set(raw_by_run) == set(RUN_DURATIONS_MIN)

    for run_id, duration_min in RUN_DURATIONS_MIN.items():
        experiment = experiments[run_id]
        sample = experiment["sample"]
        row = raw_by_run[run_id]["values"]["series"][0]

        assert experiment["method"] == "langmuir_free_evaporation"
        assert experiment["locator"]["quote"] == f"{run_id.upper()} | {duration_min}"
        assert experiment["locator"]["pdf_page_index"] == 38
        assert raw_by_run[run_id]["locator"]["pdf_page_index"] == 38
        assert row["table2"]["locator"]["pdf_page_index"] == 38
        assert experiment["locator"]["image_crop_sha256"] == TABLE_CROP
        assert experiment["conditions"]["temperature_K"]["state"]["value"] == "2173.15"
        assert experiment["conditions"]["temperature_K"]["locator"]["quote"] == STARTING_QUOTE
        assert experiment["conditions"]["temperature_K"]["locator"]["pdf_page_index"] == 7
        assert experiment["conditions"]["temperature_K"]["locator"]["image_crop_sha256"] == METHOD_CROP
        assert raw_by_run[run_id]["uncertainty"]["locator"]["pdf_page_index"] == 38

        initial = sample["initial_composition"]
        assert initial["state"]["value"]["basis"] == "printed_oxides"
        assert initial["state"]["value"]["amount_basis"] == "mole_fraction"
        assert initial["state"]["value"]["proxy_flag"] == "initial_charge_only"
        assert initial["state"]["value"]["proxy_source"] == (
            "Mendybaev et al. (2017), Table 1 starting material"
        )
        assert "FUNC starting recipe" in initial["state"]["value"]["analysis_selection_rule"]
        assert "measured run-residue analyses" in initial["state"]["value"]["analysis_selection_rule"]
        assert initial["inference"]["relation"] == "wt_pct_to_mole_fraction"
        assert "original_unit=wt_pct" in initial["inference"]["inputs"]
        starting_wt_pct = {
            "MgO": Decimal("37.9"),
            "Al2O3": Decimal("11.6"),
            "SiO2": Decimal("42.9"),
            "CaO": Decimal("7.6"),
        }
        resolved = wt_pct_to_mole_fraction(starting_wt_pct)
        expected_components = tuple(
            (name, amount.quantize(Decimal("0.000000000001")))
            for name, amount in resolved.components
        )
        stored_components = tuple(
            (name, Decimal(amount))
            for name, amount in initial["state"]["value"]["components"]
        )
        assert stored_components == expected_components
        assert initial["printed_basis_quote"] == STARTING_QUOTE
        assert initial["printed_basis_locator"]["pdf_page_index"] == 7
        assert initial["printed_basis_image_crop_sha256"] == METHOD_CROP
        assert initial["locator"]["paragraph"] == "FUNC starting"
        assert initial["locator"]["pdf_page_index"] == 38
        assert raw_by_run[run_id]["values"]["starting_glass_locator"][
            "pdf_page_index"
        ] == 38
        assert raw_by_run[run_id]["values"]["thermal_schedule_locator"][
            "pdf_page_index"
        ] == 8
        assert initial["locator"]["quote"] == "FUNC starting | 37.9 | 11.6 | 42.9 | 7.6"
        assert initial["locator"]["image_crop_sha256"] == TABLE_CROP
        assert sample["composition_role"]["value"] == "initial_charge_only"
        assert sample["composition_role"]["locator"]["quote"] == COMPOSITION_ROLE_QUOTE
        assert sample["composition_role"]["locator"]["pdf_page_index"] == 8
        assert sample["composition_role"]["locator"]["image_crop_sha256"] == PROCEDURE_CROP

        assert sample["form"]["locator"]["quote"] == LOOP_QUOTE
        assert sample["form"]["locator"]["pdf_page_index"] == 8
        assert sample["form"]["locator"]["image_crop_sha256"] == PROCEDURE_CROP
        assert sample["pretreatment"]["locator"]["quote"] == PRETREATMENT_QUOTE
        assert sample["pretreatment"]["locator"]["pdf_page_index"] == 8
        assert sample["pretreatment"]["locator"]["image_crop_sha256"] == PROCEDURE_CROP
        assert sample["container"]["state"] == {"tag": "unknown", "reason": "not_published"}
        assert sample["container"]["locator"]["quote"] == LOOP_QUOTE
        assert sample["container"]["locator"]["pdf_page_index"] == 8
        assert sample["container"]["locator"]["image_crop_sha256"] == PROCEDURE_CROP

        geometry = experiment["apparatus"]["geometry"]
        assert geometry["exposed_area_m2"]["state"] == {
            "tag": "unknown",
            "reason": "not_published",
        }
        assert geometry["orifice_diameter_m"]["state"] == {
            "tag": "unknown",
            "reason": "not_published",
        }
        assert geometry["exposed_area_m2"]["locator"]["quote"] == LOOP_QUOTE
        assert geometry["orifice_diameter_m"]["locator"]["quote"] == FURNACE_QUOTE
        assert geometry["exposed_area_m2"]["locator"]["pdf_page_index"] == 8
        assert geometry["orifice_diameter_m"]["locator"]["pdf_page_index"] == 8
        assert geometry["exposed_area_m2"]["locator"]["image_crop_sha256"] == PROCEDURE_CROP
        assert geometry["orifice_diameter_m"]["locator"]["image_crop_sha256"] == PROCEDURE_CROP

        pressure = experiment["pressure_environment"]
        assert pressure["total_pressure_Pa"]["state"]["value"] == {
            "kind": "bound",
            "bound_operator": "<",
            "bound_value": "0.0001",
        }
        assert pressure["total_pressure_Pa"]["locator"]["quote"] == STARTING_QUOTE
        assert pressure["total_pressure_Pa"]["locator"]["pdf_page_index"] == 7
        assert pressure["sweep_gas"]["state"] == {"tag": "not_applicable", "reason": "vacuum"}
        assert pressure["sweep_gas"]["locator"]["quote"] == STARTING_QUOTE
        assert pressure["sweep_gas"]["locator"]["pdf_page_index"] == 7
        assert pressure["pumping"]["base_pressure_Pa"]["state"]["value"] == {
            "kind": "point",
            "point": "0.01",
            "approximate": True,
        }
        assert pressure["pumping"]["base_pressure_Pa"]["locator"]["quote"] == PUMP_DOWN_QUOTE
        assert pressure["pumping"]["base_pressure_Pa"]["locator"]["pdf_page_index"] == 8

        duration_s = experiment["thermal_schedule"]["total_duration_s"]["state"]["value"]["point"]
        assert Decimal(duration_s) == Decimal(duration_min) * Decimal("60")

        assert row["T_C"] == 1900.0
        assert row["time_min"] == float(duration_min)
        assert row["point_conditions"]["time_min"]["state"] == {
            "tag": "value",
            "value": duration_min,
        }
        assert row["point_conditions"]["time_min"]["locator"]["image_crop_sha256"] == TABLE_CROP
        assert row["table2"]["locator"]["image_crop_sha256"] == TABLE_CROP

        phase = raw_by_run[run_id]["condensed_form"]
        assert phase["state"] == "liquid_melt"
        assert phase["quote"] == PHASE_QUOTE
        assert phase["locator"]["pdf_page_index"] == 11
        assert phase["locator"]["image_crop_sha256"] == PHASE_CROP

    migrator = Migrator(root=ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    migrated_by_run = {
        observation.experiment_id.rsplit("::", 1)[-1]: observation
        for observation in migrator.result.observations.values()
        if observation.experiment_id.rsplit("::", 1)[-1] in RUN_DURATIONS_MIN
    }
    assert set(migrated_by_run) == set(RUN_DURATIONS_MIN)
    for run_id, duration_min in RUN_DURATIONS_MIN.items():
        observation = migrated_by_run[run_id]
        experiment = migrator.result.experiments[observation.experiment_id]
        assert experiment.method.value is MethodToken.LANGMUIR_FREE_EVAPORATION
        assert experiment.sample.initial_composition.state.value.proxy_flag == "initial_charge_only"
        assert experiment.sample.container.state.is_unknown
        assert experiment.apparatus.geometry.exposed_area_m2.state.is_unknown
        assert experiment.apparatus.geometry.orifice_diameter_m.state.is_unknown
        pressure = experiment.pressure_environment
        assert pressure.total_pressure_Pa.state.value.kind is ValueKind.BOUND
        assert pressure.total_pressure_Pa.state.value.bound_operator == "<"
        assert pressure.total_pressure_Pa.state.value.bound_value == Decimal("0.0001")
        assert pressure.sweep_gas.state.is_not_applicable
        assert pressure.pumping["base_pressure_Pa"].locator is not None
        assert experiment.thermal_schedule.total_duration_s.state.value.point == (
            Decimal(duration_min) * Decimal("60")
        )
        assert observation.identity.temperature_K.value == Decimal("2173.15")
        time_min = observation.point_conditions["time_min"]
        assert time_min.state.value == Decimal(duration_min)
        assert time_min.locator is not None
        assert observation.engine is None
