from __future__ import annotations

import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import yaml
import pytest

from simulator.battery.enums import Engine, PerBasis, ResidualStatus, UncertaintyKind
from simulator.battery.migrate import (
    Migrator,
    wt_pct_to_mole_fraction,
)

TACHIBANA_TABLE3_INITIAL_MASS_G_AND_AREA_CM2 = (
    ("0.00693", "0.0821"),
    ("0.00837", "0.0969"),
    ("0.00453", "0.0655"),
    ("0.00498", "0.0713"),
    ("0.00362", "0.0560"),
    ("0.00206", "0.0449"),
    ("0.00403", "0.0605"),
    ("0.01333", "0.1357"),
    ("0.00546", "0.0738"),
    ("0.00528", "0.0850"),
    ("0.00384", "0.0703"),
    ("0.00845", "0.1133"),
    ("0.00331", "0.0637"),
    ("0.00373", "0.0603"),
    ("0.00516", "0.0757"),
    ("0.00387", "0.0667"),
    ("0.00472", "0.0767"),
    ("0.00498", "0.0752"),
    ("0.00162", "0.0336"),
    ("0.00174", "0.0343"),
    ("0.00128", "0.0302"),
    ("0.00280", "0.0521"),
    ("0.00351", "0.0544"),
    ("0.00351", "0.0507"),
    ("0.00906", "0.1089"),
    ("0.00371", "0.0621"),
    ("0.00185", "0.0338"),
)


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/tachibana-2002-enstatite-evaporation-kinetics.yaml"
V2_EXTRACT = ROOT / "data/literature/extracts-v2/tachibana-2002-enstatite-evaporation-kinetics.yaml"
BASE_SHA = "0ef47e3c09508b4b7a04e2fa09ac8098f77fafca"
RELATIVE_EXTRACT = EXTRACT.relative_to(ROOT).as_posix()
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import validate_literature_extracts as vle  # noqa: E402


def _document() -> dict:
    return yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))


def _green_document() -> dict:
    result = subprocess.run(
        ["git", "show", f"{BASE_SHA}:{RELATIVE_EXTRACT}"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return yaml.safe_load(result.stdout)


def test_tachibana_2002_table3_values_match_600_dpi_render_pins() -> None:
    document = _document()
    assert vle.validate_extract_document(
        document,
        path=EXTRACT,
        expected_source_id="tachibana-2002-enstatite-evaporation-kinetics",
        check_fidelity_match=True,
    ) == []

    species = document["species"]["enstatite"]
    assert len(species["observations"]) == 30
    for observation in species["observations"]:
        points = observation["values"]["points"]
        if observation["values"].get("quantity") == "mass_loss_fraction":
            assert len(points) == 1
            assert observation["provenance"]["series_id"].endswith(
                ("_1300C", "_1400C", "_1500C")
            )
        else:
            assert len(points) == 9
        assert all("T_C" in point for point in points)
        expected_conditions = {
            "temperature_K", "duration_h", "hydrogen_partial_pressure_bar"
        }
        if observation["values"].get("quantity") == "mass_loss_fraction":
            expected_conditions.update(
                {"sample_mass_g", "exposed_area_cm2", "sample_length_cm"}
            )
        assert all(
            set(point["point_conditions"]) == expected_conditions for point in points
        )

    table3 = next(
        row
        for row in species["context"]
        if row["observation_id"] == "tachibana_2002_table3_hydrogen_conditions_and_raw_results"
    )
    assert len(table3["values"]["rows_as_printed"]) == 27
    assert table3["values"]["rows_as_printed"][22][7] == "24.2"
    assert table3["values"]["rows_as_printed"][22][8] == "0.01561 (436)"

    context = {row["observation_id"]: row for row in species["context"]}
    conditions = context["tachibana_2002_experimental_conditions"]["values"]
    assert conditions["vacuum_preheat_C_as_printed"] == 500
    assert conditions["vacuum_preheat_duration_h_as_printed"] == "0.5 to 5"

    residue = context["tachibana_2002_forsterite_residue_composition"]
    ir_feature = residue["values"][
        "orthoenstatite_IR_absorption_feature_as_printed"
    ]
    assert ir_feature["value"]["point"] == "405"
    assert "approximate" not in ir_feature["value"]
    assert ir_feature["locator"]["published_page"] == 716
    assert residue["locator"]["published_page"] == 718
    assert context["tachibana_2002_textual_kinetics_results"]["locator"][
        "published_page"
    ] == 718

    densities = context["tachibana_2002_table6_hydrogen_flux"]["values"][
        "quoted_attributed_values"
    ]
    assert densities["attribution"] == "Carmichael, 1989"
    assert densities["method_class"] == "quoted_attributed"
    assert (
        densities["values"]["average_enstatite_density"]["value"]["point"]
        == "3.209"
    )
    assert (
        densities["values"]["average_forsterite_density"]["value"]["point"]
        == "3.213"
    )

    solar_model = context["tachibana_2002_solar_nebula_model_context"]
    assert solar_model["locator"]["published_page"] == 725
    assert context["tachibana_2002_fig10_solar_nebula_model"]["locator"][
        "published_page"
    ] == 726
    assert solar_model["values"]["kappa_en_activation_energy_restatement"][
        "value"
    ]["point"] == "458"
    assert solar_model["values"]["kappa_en_activation_energy_restatement"][
        "locator"
    ]["published_page"] == 726
    assert solar_model["values"]["kappa_en_activation_energy_restatement"][
        "units"
    ] == "kJ/mol"
    assert solar_model["values"]["kappa_en_activation_energy_restatement"][
        "method_class"
    ] == "model_derived"


def test_tachibana_hydrogen_run_facts_are_located_and_measurements_match_green() -> None:
    document = _document()
    green = _green_document()
    experiments = {row["experiment_id"]: row for row in document["experiments"]}
    assert set(experiments) == {
        "tachibana_2002_enstatite_h2_6p1e6",
        "tachibana_2002_enstatite_h2_2p0e6",
        "tachibana_2002_enstatite_h2_7p2e7",
    }

    sample = experiments["tachibana_2002_enstatite_h2_6p1e6"]["sample"]
    start = sample["initial_composition"]
    assert start["state"]["value"] == {
        "basis": "printed_oxides",
        "amount_basis": "mass_percent",
        "components": [["MgO", "39.83"], ["SiO2", "60.04"], ["V2O5", "0.12"]],
        "proxy_flag": "initial_charge_only",
        "proxy_source": "Tachibana et al. (2002), Table 1",
        "analysis_selection_rule": (
            "Use Table 1 Average (wt%) values only; do not substitute values "
            "attributed to Ito (1975)."
        ),
    }
    assert start["quote"] == (
        "Table 1, Average (wt%) values: MgO 39.83; SiO2 60.04; V2O5 0.12; "
        "MoO3 ND; Li2O —; Total 99.99."
    )
    assert start["locator"]["pdf_page_index"] == 2
    assert start["locator"]["published_page"] == 715
    assert start["locator"]["table"] == "1"
    assert start["image_crop_sha256"] == (
        "98299ecb8a71b584bf71c958af1c64ea4ad88261ef9c34d40254388ed11d709e"
    )
    assert sample["composition_role"]["value"] == "initial_charge_only"
    assert sample["composition_role"]["quote"] == (
        "In the experiments in hydrogen gas, a prism-shaped enstatite crystal "
        "was prepared by cutting off both the pyramids on the sides "
        "perpendicular to the c-axis."
    )
    assert sample["composition_role"]["locator"]["pdf_page_index"] == 2
    assert sample["composition_role"]["image_crop_sha256"] == (
        "7b13ca9599f95521ef3835ee1166737d6f8598d59c4af83e4edefb68a9460fe3"
    )
    assert sample["composition_component_status_as_printed"]["MoO3"]["state"] == {
        "tag": "unknown",
        "reason": "not_detected_by_electron_microprobe",
    }
    assert sample["composition_component_status_as_printed"]["Li2O"]["state"] == {
        "tag": "unknown",
        "reason": "not_measured",
    }

    assert sample["form"]["quote"] == (
        "In the experiments in hydrogen gas, a prism-shaped enstatite crystal "
        "was prepared by cutting off both the pyramids on the sides "
        "perpendicular to the c-axis."
    )
    assert sample["form"]["locator"]["published_page"] == 715
    assert sample["form"]["locator"]["pdf_page_index"] == 2
    assert sample["form"]["image_crop_sha256"] == (
        "7b13ca9599f95521ef3835ee1166737d6f8598d59c4af83e4edefb68a9460fe3"
    )
    assert sample["container"]["quote"] == (
        "The sample was put in a box made of molybdenum foil and set in a hot "
        "spot of the molybdenum crucible."
    )
    assert sample["container"]["locator"]["published_page"] == 715
    assert sample["container"]["locator"]["pdf_page_index"] == 2
    assert sample["container"]["image_crop_sha256"] == (
        "7b13ca9599f95521ef3835ee1166737d6f8598d59c4af83e4edefb68a9460fe3"
    )
    assert sample["geometry_as_printed"]["quote"] == (
        "The surface area of an enstatite prism (S) was measured by image "
        "analyses, assuming a perfect prism with flat surfaces. The uncertainty "
        "of the measurement of the surface area was estimated to be ~30%."
    )
    assert sample["geometry_as_printed"]["image_crop_sha256"] == (
        "7b13ca9599f95521ef3835ee1166737d6f8598d59c4af83e4edefb68a9460fe3"
    )
    assert "protoenstatite" in sample["characterization"]["state"]["value"]
    assert "clinoenstatite" in sample["characterization"]["state"]["value"]
    assert sample["characterization"]["locator"]["published_page"] == 716
    assert sample["characterization"]["image_crop_sha256"] == (
        "55046df5f9e181aed0a50a9f4abf83f85a7a020efd726d6f0d1df91ff0e35411"
    )

    partial_pressure_pa = {
        "tachibana_2002_enstatite_h2_6p1e6": "0.61",
        "tachibana_2002_enstatite_h2_2p0e6": "0.20",
        "tachibana_2002_enstatite_h2_7p2e7": "0.072",
    }
    for experiment_id, experiment in experiments.items():
        assert experiment["sample"] == sample
        assert experiment["method"]["state"]["tag"] == "unknown"
        assert "no matching" in experiment["method"]["state"]["reason"]
        assert experiment["method_quote_as_printed"]["quote"] == (
            "Furnace 2 was used in experiments in hydrogen gas because hydrogen "
            "gas could be flowed through the sample chamber."
        )
        assert experiment["method_quote_as_printed"]["locator"]["published_page"] == 715
        assert experiment["method_quote_as_printed"]["locator"]["pdf_page_index"] == 2
        assert experiment["method_quote_as_printed"]["image_crop_sha256"] == (
            "7b13ca9599f95521ef3835ee1166737d6f8598d59c4af83e4edefb68a9460fe3"
        )
        sweep_gas = experiment["pressure_environment"]["sweep_gas"]
        assert sweep_gas["locator"]["pdf_page_index"] == 2
        assert sweep_gas["state"]["value"]["partial_pressure_Pa"] == {
            "tag": "value",
            "value": partial_pressure_pa[experiment_id],
        }
        assert sweep_gas["quote"] == (
            "The hydrogen pressure in the chamber was kept constant (7.2 × 10^-7, "
            "2.0 × 10^-6, or 6.1 × 10^-6 bar) by adjusting the flow rate of "
            "hydrogen gas by a microvalve during experiments under continuous "
            "evacuation."
        )
        assert sweep_gas["image_crop_sha256"] == (
            "7b13ca9599f95521ef3835ee1166737d6f8598d59c4af83e4edefb68a9460fe3"
        )
        assert experiment["pressure_environment"]["total_pressure_Pa"]["state"] == {
            "tag": "unknown",
            "reason": "total_pressure_during_hydrogen_flow_not_separately_published",
        }
        assert experiment["pressure_environment"]["total_pressure_Pa"]["locator"][
            "pdf_page_index"
        ] == 2
        assert experiment["conditions"]["sample_chamber_pressure_before_hydrogen_bar"][
            "state"
        ]["value"]["approximate"] is True
        assert experiment["conditions"]["sample_chamber_pressure_before_hydrogen_bar"][
            "quote"
        ] == (
            "The hydrogen gas was flowed into the sample chamber after the pressure "
            "in the chamber reached ~5 × 10^-9 bar."
        )
        assert experiment["thermal_schedule"]["ramp_as_printed"]["quote"] == (
            "It took ~15 min to heat the sample from 500°C to the experimental "
            "temperature. Experimental temperatures were 1300, 1400, and 1500°C, "
            "and heating duration ranged from 1 to 44 h."
        )
        assert experiment["thermal_schedule"]["ramp_as_printed"]["locator"][
            "pdf_page_index"
        ] == 3
        assert experiment["thermal_schedule"]["cooling_or_quench"]["locator"][
            "published_page"
        ] == 716
        assert experiment["thermal_schedule"]["cooling_or_quench"]["locator"][
            "pdf_page_index"
        ] == 3
        geometry = experiment["apparatus"]["geometry"]
        assert geometry["orifice_area_m2"]["state"] == {
            "tag": "unknown",
            "reason": "not_published",
        }
        assert geometry["orifice_diameter_m"]["state"] == {
            "tag": "unknown",
            "reason": "not_published",
        }

    observations = document["species"]["enstatite"]["observations"]
    fraction_observations = [
        row
        for row in observations
        if row["values"].get("quantity") == "mass_loss_fraction"
    ]
    assert sum(len(row["values"]["points"]) for row in fraction_observations) == 27
    for observation in fraction_observations:
        assert observation["values"]["oxides_wt_pct"] == {
            "MgO": "39.83",
            "SiO2": "60.04",
            "V2O5": "0.12",
        }
        assert observation["values"]["composition_role"]["value"] == (
            "initial_charge_only"
        )
    green_observations = green["species"]["enstatite"]["observations"]
    current_points = {
        int(point["row_as_printed"]): {
            **point,
            "point_conditions": {
                key: value for key, value in point["point_conditions"].items()
                if key not in {"sample_mass_g", "exposed_area_cm2", "sample_length_cm"}
            },
        }
        for row in observations
        if row["values"].get("quantity") == "mass_loss_fraction"
        for point in row["values"]["points"]
    }
    green_points = {
        int(point["row_as_printed"]): point
        for row in green_observations
        if row["values"].get("quantity") == "mass_loss_fraction"
        for point in row["values"]["points"]
    }
    assert current_points == green_points
    current_table3 = next(
        row["values"]["rows_as_printed"]
        for row in document["species"]["enstatite"]["context"]
        if row["observation_id"]
        == "tachibana_2002_table3_hydrogen_conditions_and_raw_results"
    )
    green_table3 = next(
        row["values"]["rows_as_printed"]
        for row in green["species"]["enstatite"]["context"]
        if row["observation_id"]
        == "tachibana_2002_table3_hydrogen_conditions_and_raw_results"
    )
    assert current_table3 == green_table3
    current_context = {
        row["observation_id"]: row.get("values")
        for row in document["species"]["enstatite"]["context"]
    }
    green_context = {
        row["observation_id"]: row.get("values")
        for row in green["species"]["enstatite"]["context"]
    }
    assert current_context == green_context


def test_tachibana_2002_migration_preserves_conditions_for_every_row(monkeypatch) -> None:
    document = _document()
    migrator = Migrator(root=ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()

    result = migrator.result
    assert result.validation is not None
    assert not result.validation.hard_issues
    assert len(result.observations) == 54

    table3 = next(
        row
        for row in document["species"]["enstatite"]["context"]
        if row["observation_id"] == "tachibana_2002_table3_hydrogen_conditions_and_raw_results"
    )
    raw_rows = table3["values"]["rows_as_printed"]
    pressures = [
        Decimal(value.replace(" × 10^", "E"))
        for value in (
            table3["values"]["pressure_group_1_bar_as_printed"],
            table3["values"]["pressure_group_2_bar_as_printed"],
            table3["values"]["pressure_group_3_bar_as_printed"],
        )
    ]
    from simulator.battery.residue import _mass_loss_method_for_prediction

    for observation in result.observations.values():
        conditions = observation.point_conditions
        assert conditions is not None
        expected_condition_keys = {
            "temperature_K",
            "duration_h",
            "hydrogen_partial_pressure_bar",
        }
        is_mass_loss_fraction = (
            observation.identity.quantity.is_value
            and observation.identity.quantity.value.value == "mass_loss_fraction"
        )
        if is_mass_loss_fraction:
            assert observation.provenance is not None
            assert observation.provenance["series_id"] in {
                f"tachibana_2002_table3_h2_{pressure}_{temperature}C"
                for pressure in ("6p1e6", "2p0e6", "7p2e7")
                for temperature in (1300, 1400, 1500)
            }
            expected_condition_keys.update({
                "composition", "sample_mass_g", "exposed_area_cm2", "sample_length_cm"
            })
            assert observation.uncertainty.kind is UncertaintyKind.DERIVED
            assert observation.uncertainty.derivation is not None
            assert observation.uncertainty.derivation.relation == (
                "tachibana_2002_balance_precision_mass_loss_fraction_uncertainty"
            )
            precision = dict(observation.uncertainty.derivation.parameters)[
                "microbalance_precision_mg"
            ]
            assert precision.state.value == Decimal("0.1")
            assert precision.locator is not None
            assert precision.locator.published_page == 716
            assert precision.locator.pdf_page_index == 3
        assert set(conditions) == expected_condition_keys
        expected_row = observation.locator.note.removeprefix("row=")
        assert observation.locator.note == f"row={expected_row}"
        raw_row = raw_rows[int(expected_row) - 1]
        for key in conditions:
            assert conditions[key].state.is_value
            assert conditions[key].locator is not None
            assert conditions[key].locator.published_page == 721
            assert conditions[key].locator.table == "3"
        temperature = conditions["temperature_K"]
        assert temperature.state.value == observation.identity.temperature_K.value
        assert observation.identity.temperature_K.value == (
            Decimal(raw_row[0]) + Decimal("273.15")
        )
        assert conditions["duration_h"].state.value == Decimal(raw_row[1])
        pressure_index = (int(expected_row) - 1) // 9
        assert conditions["hydrogen_partial_pressure_bar"].state.value == pressures[
            pressure_index
        ]
        if is_mass_loss_fraction:
            decision = _mass_loss_method_for_prediction(
                result.experiments[observation.experiment_id],
                observation=observation,
            )
            assert decision.total_pressure_Pa == pytest.approx(
                (0.61, 0.20, 0.072)[pressure_index]
            )
            assert decision.regime == "free_molecular"
            assert decision.buffered_fO2_log is None
            assert not any(
                flag.startswith("mass_loss_ambient_air_redox_default:")
                for flag in decision.flags
            )
            assert any(
                flag.startswith(
                    "mass_loss_method_assumption: hydrogen_pressure_used_as_total_pressure;"
                )
                for flag in decision.flags
            )
            assert any(
                flag.startswith(
                    "mass_loss_method_assumption: hydrogen_reduction_not_modelled:"
                )
                for flag in decision.flags
            )
            mass_g, area_cm2 = TACHIBANA_TABLE3_INITIAL_MASS_G_AND_AREA_CM2[
                int(expected_row) - 1
            ]
            for key, value, printed_header in (
                ("sample_mass_g", mass_g, "W0 (g)"),
                ("exposed_area_cm2", area_cm2, "S (cm2)"),
                ("sample_length_cm", raw_row[2], "c0 (cm)"),
            ):
                condition = conditions[key]
                assert condition.state.value == Decimal(value)
                assert condition.locator is not None
                assert condition.locator.published_page == 721
                assert condition.locator.pdf_page_index == 8
                assert condition.locator.table == "3"
                assert condition.locator.note == (
                    f"row={expected_row}; {printed_header}"
                )
    from simulator.battery.residue import (
        _mass_loss_area_inputs,
        _mass_loss_fraction_uncertainty_from_independent_weighings,
        _duration_seconds_with_source,
        predict_mass_loss_fraction,
    )

    tachibana_row = next(
        observation
        for observation in result.observations.values()
        if observation.observation_id.startswith(
            "tachibana-2002-enstatite-evaporation-kinetics::"
            "tachibana_2002_table3_h2_6p1e6_mass_loss_fraction"
        )
        and observation.locator is not None
        and observation.locator.note == "row=1"
    )
    assert tachibana_row.observation_id.startswith(
        "tachibana-2002-enstatite-evaporation-kinetics::"
        "tachibana_2002_table3_h2_6p1e6_mass_loss_fraction_row_01::"
    )
    assert tachibana_row.value.point == Decimal("0.079")
    row1_mass_mg = (
        tachibana_row.point_conditions["sample_mass_g"].state.value * Decimal("1000")
    )
    assert row1_mass_mg == Decimal("6.93")
    row1_precision = dict(tachibana_row.uncertainty.derivation.parameters)[
        "microbalance_precision_mg"
    ]
    assert row1_precision.state.value == Decimal("0.1")
    assert _mass_loss_fraction_uncertainty_from_independent_weighings(
        0.0, 10.0, 0.1
    ) == pytest.approx(0.0141421356)
    assert _mass_loss_fraction_uncertainty_from_independent_weighings(
        float(tachibana_row.value.point),
        float(row1_mass_mg),
        float(row1_precision.state.value),
    ) == pytest.approx(0.0196176, rel=1e-6)
    duration_s, duration_source = _duration_seconds_with_source(
        result.experiments[tachibana_row.experiment_id], tachibana_row
    )
    assert duration_s == 28800.0
    assert duration_source == (
        "point_conditions.duration_h (published_page=721, "
        "pdf_page_index=8, table=3)"
    )
    area_inputs = _mass_loss_area_inputs(
        result.experiments[tachibana_row.experiment_id],
        tachibana_row,
        {},
        sample_mass_kg=0.0001,
    )
    assert area_inputs[0] > 0.0
    tachibana_area_cm2 = Decimal(
        TACHIBANA_TABLE3_INITIAL_MASS_G_AND_AREA_CM2[0][1]
    )
    assert area_inputs[0] == pytest.approx(
        float(tachibana_area_cm2 / Decimal("10000"))
    )
    assert area_inputs[3] is None
    for engine in ("internal-analytical", "openimcc"):
        prediction = predict_mass_loss_fraction(
            engine,
            result.experiments[tachibana_row.experiment_id],
            temperature_K=float(tachibana_row.identity.temperature_K.value),
            observation=tachibana_row,
        )
        omission_flag = next(
            flag
            for flag in prediction.engine_flags
            if flag.startswith("unsupported_component_omitted: V2O5=")
        )
        omitted_wt_pct = Decimal(
            omission_flag.split("V2O5=", 1)[1].split(" wt%", 1)[0]
        )
        assert float(omitted_wt_pct) == pytest.approx(0.120012)
        assert any(
            flag.startswith(
                "mass_loss_method_assumption: "
                "hydrogen_reduction_not_modelled: pH2="
            )
            and "authority=extrapolated" in flag
            for flag in prediction.engine_flags
        )
        assert any(
            flag.startswith(
                "mass_loss_uncertainty_derived_from_printed_instrument_precision: "
            )
            and "precision=0.1 mg" in flag
            and "published_page=716" in flag
            for flag in prediction.engine_flags
        )
    import simulator.battery.composition as composition_module
    from simulator.battery.residue import ResidueInventoryRefusal

    def mutate_to_pass_every_component(
        components, *, engine_components, retain_components=()
    ):
        return (
            tuple(
                (str(name), Decimal(str(amount)))
                for name, amount in components.items()
            ),
            (),
        )

    monkeypatch.setattr(
        composition_module,
        "partition_engine_components",
        mutate_to_pass_every_component,
    )
    with pytest.raises(ResidueInventoryRefusal) as mutated_projection:
        predict_mass_loss_fraction(
            "internal-analytical",
            result.experiments[tachibana_row.experiment_id],
            temperature_K=float(tachibana_row.identity.temperature_K.value),
            observation=tachibana_row,
        )
    assert mutated_projection.value.reason == "internal_analytical_invalid_composition"
    with pytest.raises(ResidueInventoryRefusal) as mutated_openimcc_projection:
        predict_mass_loss_fraction(
            "openimcc",
            result.experiments[tachibana_row.experiment_id],
            temperature_K=float(tachibana_row.identity.temperature_K.value),
            observation=tachibana_row,
        )
    assert mutated_openimcc_projection.value.reason == "imcc_component_outside_domain"
    assert duration_s == 28800.0
    assert duration_source == (
        "point_conditions.duration_h (published_page=721, "
        "pdf_page_index=8, table=3)"
    )

    fraction_rows = {
        observation.locator.note.removeprefix("row="): observation
        for observation in result.observations.values()
        if observation.locator is not None
        and observation.locator.note is not None
        and observation.identity.quantity.is_value
        and observation.identity.quantity.value.value == "mass_loss_fraction"
    }
    assert set(fraction_rows) == {str(row) for row in range(1, 28)}
    v2 = yaml.safe_load(V2_EXTRACT.read_text(encoding="utf-8"))
    v2_ids = {
        row["observation_id"]
        for row in v2["observations"]
        if row["identity"]["quantity"].get("value") == "mass_loss_fraction"
    }
    assert len(v2_ids) == 27

    expected_composition = wt_pct_to_mole_fraction(
        {
            "MgO": Decimal("39.83"),
            "SiO2": Decimal("60.04"),
            "V2O5": Decimal("0.12"),
        }
    )
    for observation in fraction_rows.values():
        composition = observation.identity.composition
        assert composition is not None and composition.is_value
        assert composition.value.components == expected_composition.components
        assert composition.value.proxy_flag == "initial_charge_only"

        per = observation.identity.per
        assert per is not None and per.is_value
        assert per.value is PerBasis.INITIAL_MASS


@pytest.fixture(scope="module")
def tachibana_table3_score_data():
    from simulator.battery.enums import Quantity
    from tests.battery.factories import migrate_one_extract

    migrator = migrate_one_extract(ROOT, EXTRACT)
    migrator.finalize()
    result = migrator.result
    observations = {
        row.locator.note.removeprefix("row="): row
        for row in result.observations.values()
        if row.locator is not None
        and row.locator.note is not None
        and row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.MASS_LOSS_FRACTION
    }
    assert set(observations) == {str(row) for row in range(1, 28)}
    return result, observations


@pytest.mark.parametrize("row_number", range(1, 28))
@pytest.mark.parametrize("engine", (Engine.INTERNAL_ANALYTICAL, Engine.OPENIMCC))
def test_tachibana_table3_fraction_scores_with_each_supported_engine(
    row_number,
    engine,
    tachibana_table3_score_data,
) -> None:
    from simulator.battery.enums import NoticeKind, Rail
    from simulator.battery.score import (
        FLAGGED_STRATUM_MASS_LOSS_ASSUMPTION,
        ScoreContext,
        flagged_strata,
        residual_key_slots,
        score_store,
    )

    result, observations = tachibana_table3_score_data
    observation = observations[str(row_number)]
    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations={observation.observation_id: observation},
        root=ROOT,
    )
    residuals, _candidates = score_store(
        context,
        engines=(engine,),
        rail=Rail.PYROLYSIS_YIELD,
    )
    assert len(residuals) == 1
    residual = residuals[0]
    assert Engine(residual_key_slots(residual.key)[2]) is engine
    assert residual.numeric is not None, (
        row_number,
        engine.value,
        residual.status.value,
        residual.refusal,
    )
    assert residual.status is ResidualStatus.NO_BAND, (
        row_number,
        engine.value,
        residual.status.value,
    )
    hydrogen_notice = next(
        notice
        for notice in residual.notices
        if "hydrogen_reduction_not_modelled" in notice.reason
    )
    assert hydrogen_notice.kind is NoticeKind.FALLBACK
    assert FLAGGED_STRATUM_MASS_LOSS_ASSUMPTION in flagged_strata(
        (hydrogen_notice,)
    )
    assert not any(
        notice.reason.startswith("mass_loss_ambient_air_redox_default:")
        for notice in residual.notices
    )


def test_tachibana_scoring_prints_the_imported_openimcc_module(capsys) -> None:
    import openimcc

    assert openimcc.__file__
    with capsys.disabled():
        print(f"OPENIMCC_IMPORTED_FILE={openimcc.__file__}")


def test_tachibana_2002_deferred_figures_are_context_only() -> None:
    document = _document()
    figures = [
        row
        for row in document["species"]["enstatite"]["context"]
        if row.get("type") == "figure_record"
    ]
    assert len(figures) == 10
    for figure in figures:
        values = figure["values"]
        assert values["digitisation"] == "deferred to a figure pass"
        assert values["axes_as_printed"]
        assert values["series"]
        assert all("marker_count" in series for series in values["series"])
        assert "points" not in values


def test_tachibana_2002_fidelity_pin_rejects_a_mutated_table3_value() -> None:
    document = _document()
    assert vle.check_all_fidelity_samples_match(document, label="tachibana-2002") == []

    document["species"]["enstatite"]["observations"][0]["values"]["points"][0][
        "mass_loss_pct"
    ] = "7.8"
    assert vle.check_all_fidelity_samples_match(
        document, label="tachibana-2002-mutated"
    )


def test_tachibana_v2_twin_pins_initial_mass_and_exposed_area() -> None:
    document = yaml.safe_load(V2_EXTRACT.read_text(encoding="utf-8"))
    rows = {
        int(row["locator"]["note"].removeprefix("row=")): row
        for row in document["observations"]
        if row["identity"]["quantity"].get("value") == "mass_loss_fraction"
    }
    assert set(rows) == set(range(1, 28))
    assert rows[1]["observation_id"] == (
        "tachibana-2002-enstatite-evaporation-kinetics::"
        "tachibana_2002_table3_h2_6p1e6_mass_loss_fraction::"
        "T=1573.15:row=1:h=ea833cfbc1a1"
    )
    for row_number, (mass_g, area_cm2) in enumerate(
        TACHIBANA_TABLE3_INITIAL_MASS_G_AND_AREA_CM2, start=1
    ):
        row = rows[row_number]
        for key, value, printed_header in (
            ("sample_mass_g", mass_g, "W0 (g)"),
            ("exposed_area_cm2", area_cm2, "S (cm2)"),
        ):
            condition = row["point_conditions"][key]
            assert Decimal(str(condition["state"]["value"])) == Decimal(
                value
            )
            assert condition["locator"]["published_page"] == 721
            assert condition["locator"]["pdf_page_index"] == 8
            assert condition["locator"]["table"] == "3"
            assert condition["locator"]["note"] == (
                f"row={row_number}; {printed_header}"
            )
