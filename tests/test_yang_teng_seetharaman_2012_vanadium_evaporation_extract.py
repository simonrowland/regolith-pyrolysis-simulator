"""Printed prose mass-loss summaries and deferred figure records."""

from decimal import Decimal
from pathlib import Path

import yaml

from simulator.battery.enums import EvidenceClass, MethodToken, Quantity, ValueKind
from simulator.battery.migrate import Migrator

ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/yang-teng-seetharaman-2012-vanadium-evaporation.yaml"
EXPECTED = {
    "yang_2012_results_oxygen_mass_loss_fraction": "1",
    "yang_2012_results_air_mass_loss_fraction": "0.9",
    "yang_2012_results_co2_mass_loss_fraction": "0.35",
}
GREEN_TEMPERATURES = {
    "yang_2012_results_oxygen_mass_loss_fraction": "1873",
    "yang_2012_results_air_mass_loss_fraction": "1873",
    "yang_2012_results_co2_mass_loss_fraction": "1873",
}


def test_printed_mass_loss_values_migrate_with_species_phase_temperature_and_atmosphere() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    observations = document["species"]["V2O5"]["observations"]
    assert len(observations) == 3
    assert {row["observation_id"]: row["values"]["mass_loss_fraction"] for row in observations} == EXPECTED
    raw_by_id = {row["observation_id"]: row for row in observations}
    assert {
        row["observation_id"]: row["values"]["T_K"] for row in observations
    } == GREEN_TEMPERATURES
    for raw in observations:
        assert "homogeneous liquid phase" in raw["locator"]["note"]
        assert "2d848b813348f14ad803700f7ff52cf2e4e33a3da29d6b0dbd6de0b83f59ce6d" in raw["locator"]["note"]
        assert raw["values"]["composition_role"]["value"] == "initial_charge_only"
    oxygen_raw = raw_by_id["yang_2012_results_oxygen_mass_loss_fraction"]
    oxygen_note = oxygen_raw["locator"]["note"]
    assert "(σ = 1) is attained at 1873 K" in oxygen_note
    assert "The corresponding values obtained in air and CO2 are 0.9 and 0.35" in oxygen_note
    assert "fbbd0fe8f3637823e974e9b345a3a6cd6746bccd63e832b19b97328db790e352" in oxygen_note
    assert oxygen_raw["values"]["duration_hours_as_printed"] == "about 6"
    for observation_id in (
        "yang_2012_results_air_mass_loss_fraction",
        "yang_2012_results_co2_mass_loss_fraction",
    ):
        raw = raw_by_id[observation_id]
        assert "(σ = 1) is attained at 1873 K" in raw["locator"]["note"]
        assert "The corresponding values obtained in air and CO2 are 0.9" in raw["locator"]["note"]
        assert raw["values"]["duration_hours_as_printed"] == "not separately stated for this corresponding value"

    experiments = {row["experiment_id"]: row for row in document["experiments"]}
    assert set(experiments) == {
        "yang_2012_oxygen_tga_1873k",
        "yang_2012_air_tga_1873k",
        "yang_2012_co2_tga_1873k",
    }
    oxygen_experiment = experiments["yang_2012_oxygen_tga_1873k"]
    assert oxygen_experiment["locator"]["page"] == 1
    assert oxygen_experiment["locator"]["pdf_page_index"] == 0
    sample = oxygen_experiment["sample"]
    method_note = oxygen_experiment["locator"]["note"]
    temperature_note = oxygen_experiment["conditions"]["temperature_K"]["locator"]["note"]
    schedule = oxygen_experiment["thermal_schedule"]["method"]
    assert schedule["locator"]["page"] == 2
    assert schedule["locator"]["pdf_page_index"] == 1
    schedule_note = schedule["locator"]["note"]
    apparatus = oxygen_experiment["apparatus"]
    initial = sample["initial_composition"]["state"]["value"]
    assert sample["initial_composition"]["locator"]["page"] == 1
    assert sample["initial_composition"]["locator"]["pdf_page_index"] == 0
    assert initial == {
        "basis": "printed_formula_stoichiometry",
        "amount_basis": "mol_inventory",
        "components": [["V2O5", "1"]],
        "proxy_flag": "initial_charge_only",
        "proxy_source": "Yang et al. (2012), Materials and Sample preparation",
        "analysis_selection_rule": (
            "Use the named V2O5 starting reagent formula only. The paper "
            "reports 99.6 pct purity but does not identify or quantify the "
            "remaining material, and does not measure the run composition."
        ),
    }
    assert sample["composition_role"]["value"] == "initial_charge_only"
    charge_note = sample["initial_composition"]["locator"]["note"]
    assert "V2O5 with a purity of 99.6 pct" in charge_note
    assert "a251a6f648f77579cfb0cd1d822a9379e86de3479ceb49efb4b87d85816fc055" in charge_note
    assert "Fine powder was pressed into pellets (diameter = 16 mm)" in sample["form"]["locator"]["note"]
    assert "a251a6f648f77579cfb0cd1d822a9379e86de3479ceb49efb4b87d85816fc055" in sample["form"]["locator"]["note"]
    assert "Pieces from the pellet weighing approximately 100 mg" in sample["mass_kg"]["locator"]["note"]
    assert "a251a6f648f77579cfb0cd1d822a9379e86de3479ceb49efb4b87d85816fc055" in sample["mass_kg"]["locator"]["note"]
    assert "16 mm diameter" in sample["form"]["state"]["value"]
    assert "individual TGA-piece shape and dimensions are not stated" in sample["form"]["state"]["value"]
    assert sample["surface_area_m2"]["state"]["reason"] == "sample_piece_geometry_not_published"
    assert "dimensions or exposed area" in sample["surface_area_m2"]["locator"]["note"]
    assert "99.99 pct purity" in sample["container"]["state"]["value"]
    assert "0.1 mm thick" in sample["container"]["state"]["value"]
    assert "purity of 99.99 pct" in sample["container"]["locator"]["note"]
    assert "6ba7298f4c1260b78b2014d2c8c9a1979352822c2a5d2a58aeadef736cd8afa3" in sample["container"]["locator"]["note"]
    assert "purity basis and residual-component composition are not reported" in (
        sample["characterization"]["state"]["value"]
    )
    assert oxygen_experiment["method"] == "tga"
    assert "SETARAM TGA-92" in method_note
    assert "having an accuracy of 1 μg." in method_note
    assert "6ba7298f4c1260b78b2014d2c8c9a1979352822c2a5d2a58aeadef736cd8afa3" in method_note
    assert "1873 K" in temperature_note
    assert "fbbd0fe8f3637823e974e9b345a3a6cd6746bccd63e832b19b97328db790e352" in temperature_note
    assert "The sample was maintained at the target temperature" in schedule_note
    assert "20 K/min in argon atmosphere at a flow rate of 50 Nml/min" in schedule_note
    assert "under isothermal conditions" in schedule_note
    assert "35 K/min after the experiment" in schedule_note
    assert "registered every 2 seconds by the computer" in schedule_note
    assert "07d081dd4b7ef5f45d8267b376488ff872e79efd378d92fa0a386b598d3e85db" in schedule_note
    assert "400 Nml/min" in schedule["state"]["value"]
    assert "50 Nml/min" in schedule["state"]["value"]
    assert "20 K/min" in schedule["state"]["value"]
    assert "35 K/min" in schedule["state"]["value"]
    sensor = apparatus["temperature_measurement"]["sensor"]
    assert "even temperature zone reported as ±1 K".casefold() in sensor["state"]["value"].casefold()
    assert "Pt-30 pct Rh/Pt-6 pct Rh thermocouple" in sensor["locator"]["note"]
    assert "bec9c759aaa19649e5f96db7519f0c7fea4e9e92acb12e7acb42e9fdead1db04" in sensor["locator"]["note"]
    assert "furnace as graphite" in apparatus["cell_material_and_liner"]["state"]["value"]
    assert "Graphite Furnace" in apparatus["cell_material_and_liner"]["locator"]["note"]
    orifice = apparatus["geometry"]["orifice_diameter_m"]
    assert orifice["state"]["reason"] == "not_published"
    assert "33998758fb516e0ede0658b283b1c25d244c3c941b5178501cf0b613fdf0286d" in orifice["locator"]["note"]
    pressure = oxygen_experiment["pressure_environment"]
    assert pressure["total_pressure_Pa"]["state"]["reason"] == "not_published"
    assert pressure["total_pressure_Pa"]["locator"]["page"] == 2
    assert pressure["total_pressure_Pa"]["locator"]["pdf_page_index"] == 1
    assert "total pressure is not stated" in pressure["total_pressure_Pa"]["locator"]["note"]
    assert "bec9c759aaa19649e5f96db7519f0c7fea4e9e92acb12e7acb42e9fdead1db04" in (
        pressure["total_pressure_Pa"]["locator"]["note"]
    )
    assert pressure["sweep_gas"]["state"]["tag"] == "unknown"
    assert pressure["sweep_gas"]["locator"]["page"] == 2
    assert pressure["sweep_gas"]["locator"]["pdf_page_index"] == 1
    assert oxygen_experiment["pressure_environment"]["regime"]["regime_class"]["tag"] == "unknown"
    gas_supply = document["species"]["V2O5"]["context"][0]["values"]
    context_note = document["species"]["V2O5"]["context"][0]["locator"]["note"]
    assert "air (technical grade), argon (99.999 pct)," in gas_supply["gas_supply_as_printed"]
    assert gas_supply["atmosphere_roles_as_printed"] == (
        "Air, oxygen, and carbon dioxide were used as oxidant as well as carrier gases."
    )
    assert "Oxygen-gas purity is not stated" in gas_supply["note"]
    assert "8de1b5d21d0c67e6be11525cc1b99f7c4e78e2aeeff965010cb5e4952f76fd62" in context_note
    assert "1d997585079a28fd3bcd331e686be60c366e75760bf860fff6944246e624e213" in context_note
    assert "a251a6f648f77579cfb0cd1d822a9379e86de3479ceb49efb4b87d85816fc055" in context_note

    migrator = Migrator(root=ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    result = migrator.result
    assert len(result.observations) == 3
    assert not result.validation.hard_issues
    assert not result.registry_issues
    by_id = {row.observation_id.rsplit("::", 1)[-1]: row for row in result.observations.values()}
    experiment_for = {
        "yang_2012_results_oxygen_mass_loss_fraction": "yang_2012_oxygen_tga_1873k",
        "yang_2012_results_air_mass_loss_fraction": "yang_2012_air_tga_1873k",
        "yang_2012_results_co2_mass_loss_fraction": "yang_2012_co2_tga_1873k",
    }
    gas_for = {
        "yang_2012_results_oxygen_mass_loss_fraction": "Oxygen",
        "yang_2012_results_air_mass_loss_fraction": "Air",
        "yang_2012_results_co2_mass_loss_fraction": "CO2",
    }
    for observation_id, expected in EXPECTED.items():
        row = by_id[observation_id]
        raw_row = raw_by_id[observation_id]
        assert raw_row["locator"]["page"] == 3
        assert raw_row["locator"]["pdf_page_index"] == 2
        atmosphere_note = raw_row["point_conditions"]["atmosphere"]["locator"]["note"]
        assert raw_row["point_conditions"]["atmosphere"]["locator"][
            "pdf_page_index"
        ] == 1
        assert row.identity.quantity.value is Quantity.MASS_LOSS_FRACTION
        assert row.identity.species.formula == "V2O5"
        assert row.identity.species.phase.value.value == "l"
        assert row.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
        assert row.value.kind is ValueKind.POINT
        assert row.value.point == Decimal(expected)
        assert row.identity.temperature_K.is_value
        assert row.identity.temperature_K.value == Decimal(GREEN_TEMPERATURES[observation_id])
        temperature = row.point_conditions["temperature_K"]
        assert temperature.state.value == Decimal(GREEN_TEMPERATURES[observation_id])
        assert temperature.locator is not None
        assert row.point_conditions["atmosphere"].state.is_value
        assert row.point_conditions["atmosphere"].locator is not None
        assert "argon atmosphere at a flow rate of 50 Nml/min" in atmosphere_note
        assert "400 Nml/min" in atmosphere_note
        assert "fbbd0fe8f3637823e974e9b345a3a6cd6746bccd63e832b19b97328db790e352" in atmosphere_note
        assert gas_for[observation_id] in row.point_conditions["atmosphere"].state.value
        assert "carrier gas" in row.point_conditions["atmosphere"].state.value
        assert "400 Nml/min" in row.point_conditions["atmosphere"].state.value
        assert "50 Nml/min" in row.point_conditions["atmosphere"].state.value
        assert row.point_conditions["duration_h"].state.value.point == Decimal("7")
        assert row.point_conditions["duration_h"].locator is not None
        assert row.point_conditions["composition"].state.value.proxy_flag == "initial_charge_only"
        assert row.identity.composition.is_value
        assert row.identity.composition.value.proxy_flag == "initial_charge_only"

        experiment = result.experiments[row.experiment_id]
        assert experiment.method.value is MethodToken.TGA
        assert experiment.sample.initial_composition.state.is_value
        assert experiment.sample.initial_composition.state.value.as_map() == {"V2O5": Decimal("1")}
        assert experiment.sample.initial_composition.state.value.proxy_flag == "initial_charge_only"
        assert experiment.sample.mass_kg.state.value.point == Decimal("0.0001")
        assert experiment.sample.form.state.is_value
        assert "16 mm diameter" in experiment.sample.form.state.value
        assert experiment.sample.container.state.is_value
        assert "99.99 pct purity" in experiment.sample.container.state.value
        assert experiment.sample.surface_area_m2.state.is_unknown
        assert experiment.sample.surface_area_m2.state.reason == "sample_piece_geometry_not_published"
        assert experiment.apparatus.geometry.orifice_diameter_m.state.is_unknown
        assert experiment.pressure_environment.total_pressure_Pa.state.is_unknown
        assert experiment.pressure_environment.sweep_gas.state.is_unknown
        assert experiment.thermal_schedule.setpoints_and_holds[0].hold_duration_s.state.value.point == Decimal("25200")
        assert row.experiment_id.endswith(experiment_for[observation_id])
        assert raw_row["values"]["mass_loss_fraction"] == expected


def test_all_thirteen_figures_are_deferred_without_numeric_points() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    figures = [row for row in document["species"]["V2O5"]["context"] if row["type"] == "figure_record"]
    assert len(figures) == 13
    assert {row["locator"]["figure"] for row in figures} == {str(n) for n in range(1, 14)}
    assert all(row["values"].get("digitisation") == "deferred to a figure pass" for row in figures)
    assert all(all("marker_count" in series for series in row["values"]["series"]) for row in figures)
