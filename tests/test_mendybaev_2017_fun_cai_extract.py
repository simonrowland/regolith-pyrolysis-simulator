from __future__ import annotations

import subprocess
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import yaml

from simulator.battery.enums import MethodToken, ValueKind
from simulator.battery.migrate import Migrator, wt_pct_to_mole_fraction


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/mendybaev-2017-fun-cai-lab-evaporation.yaml"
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
            if isinstance(row.get("table2"), dict):
                row["table2"].pop("locator", None)
            rows.append(row)
        result[run_id] = {"T_C": observation.get("T_C"), "series": rows}
    return result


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
