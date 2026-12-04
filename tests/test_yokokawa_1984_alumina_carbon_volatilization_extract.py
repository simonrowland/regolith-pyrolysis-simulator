"""Table 1 mass-loss values and temperature binding for Yokokawa et al. (1984)."""

from decimal import Decimal
from pathlib import Path

import yaml

from simulator.battery.enums import EvidenceClass, MethodToken, Quantity, ValueKind
from simulator.battery.migrate import Migrator


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/yokokawa-1984-alumina-carbon-volatilization.yaml"
# Green 0ef47e3c09508b4b7a04e2fa09ac8098f77fafca pins all Table 1 numeric cells.
P190_CROP = "7cf4aa153654bc0a434fa37e8181e134b312e7e5dacba029a3d0d90e10822566"
P194_MULLITE_CROP = "6885a020e872f89b8ac59280b57d5117d3383b6ec0f5f2bb2d0eb00f53db3cb5"
P191_THERMAL_CROP = "cd0fdba5dcef60620d78f8e362bc33cfa9426ed0f72386090e70bcaa8195da68"
P191_TABLE1_CROP = "3880dcd4ae072d3dda1dad669b5fe777132c1ffa73baca0bc22d106e5debacb3"
EXPECTED = {
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r03_c06": "0.711",
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r04_c06": "0.920",
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r05_c06": "0.564",
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r06_c06": "0.694",
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r07_c06": "0.684",
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r08_c06": "0.756",
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r09_c06": "0.888",
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r10_c06": "0.896",
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r11_c06": "0.989",
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r12_c06": "0.752",
    "yokokawa_1984_table1_series_a_event_mass_loss_fraction": "0.86",
    "yokokawa_1984_table1_series_b_event_mass_loss_fraction": "0.86",
    "yokokawa_1984_table1_series_c_event_mass_loss_fraction": "0.85",
    "yokokawa_1984_table1_series_d_event_mass_loss_fraction": "0.76",
    "yokokawa_1984_table1_series_e_event_mass_loss_fraction": "0.67",
    "yokokawa_1984_table1_series_f_event_mass_loss_fraction": "0.97",
}
EXPECTED_MASSES = {
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r03_c06": ("(b)", "22.8", "6.6"),
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r04_c06": ("(b)", "33.6", "2.7"),
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r05_c06": ("(b)", "36.9", "16.1"),
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r06_c06": ("(b)", "19.6", "6.0"),
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r07_c06": ("(b)", "23.4", "7.4"),
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r08_c06": ("(b)", "20.9", "5.1"),
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r09_c06": ("(b)", "19.7", "2.2"),
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r10_c06": ("(b)", "18.2", "1.9"),
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r11_c06": ("(b)", "19.0", "0.2"),
    "yokokawa_1984_alumina_carbon_volatilization_p005_t01_r12_c06": ("(b)", "22.2", "5.5"),
}
# Green 0ef47e3c09508b4b7a04e2fa09ac8098f77fafca pins the series-4 event cells.
EXPECTED_SERIES_4 = {
    "yokokawa_1984_table1_series_a_event_mass_loss_fraction": (
        "4-a", "1908", "56.3", "-0.1", "1.002"
    ),
    "yokokawa_1984_table1_series_b_event_mass_loss_fraction": (
        "4-b", "1908", "61.5", "-5.5", "1.089"
    ),
    "yokokawa_1984_table1_series_c_event_mass_loss_fraction": (
        "4-c", "1898", "56.2", "-3.9", "1.069"
    ),
    "yokokawa_1984_table1_series_d_event_mass_loss_fraction": (
        "4-d", "1853", "46.3", "-2.9", "1.063"
    ),
    "yokokawa_1984_table1_series_e_event_mass_loss_fraction": (
        "4-e", "1813", "51.1", "-1.4", "1.027"
    ),
    "yokokawa_1984_table1_series_f_event_mass_loss_fraction": (
        "4-f", "1913", "56.6", "-6.8", "1.120"
    ),
}
EXPECTED_EXPERIMENTS = (
    "yokokawa-1984-t1-1a",
    "yokokawa-1984-t1-1b",
    "yokokawa-1984-t1-2a",
    "yokokawa-1984-t1-2b",
    "yokokawa-1984-t1-2c",
    "yokokawa-1984-t1-2d",
    "yokokawa-1984-t1-2e",
    "yokokawa-1984-t1-2f",
    "yokokawa-1984-t1-3a",
    "yokokawa-1984-t1-3b",
    "yokokawa-1984-t1-4a",
    "yokokawa-1984-t1-4b",
    "yokokawa-1984-t1-4c",
    "yokokawa-1984-t1-4d",
    "yokokawa-1984-t1-4e",
    "yokokawa-1984-t1-4f",
)
EXPECTED_COMPOSITIONS = {
    "yokokawa-1984-t1-2a": (("Al2O3", "1"), ("C", "3")),
    "yokokawa-1984-t1-3a": (("Al2O3", "1"), ("Al4C3", "1")),
    "yokokawa-1984-t1-3b": (("Al2O3", "1"), ("SiC", "3")),
    "yokokawa-1984-t1-4a": (("Al2O3", "2"), ("SiO2", "3"), ("C", "12")),
    "yokokawa-1984-t1-4b": (("Al2O3", "3"), ("SiO2", "2"), ("C", "13")),
}
EXPECTED_PRINTED_QUOTES = {
    "yokokawa-1984-t1-1a": "1-a Al4O4C (b)",
    "yokokawa-1984-t1-1b": "1-b Al2OC (b)",
    "yokokawa-1984-t1-2a": "2-a Al2O3 + 3C (b)",
    "yokokawa-1984-t1-2b": "2-b (Al2O3 + 3C) + SiC <5 mass % (b)",
    "yokokawa-1984-t1-2c": "2-c (Al2O3 + 3C) + Si3N4 <5 mass % (b)",
    "yokokawa-1984-t1-2d": "2-d (Al2O3 + 3C) + (Fe2O3 + 3C) <5 mass % (b)",
    "yokokawa-1984-t1-2e": "2-e (Al2O3 + 3C) + (Fe2O3 + 3C) <10 mass % (b)",
    "yokokawa-1984-t1-2f": "2-f (Al2O3 + 3C) + (Fe2O3 + 3C) <20 mass % (b)",
    "yokokawa-1984-t1-3a": "3-a Al2O3 + Al4C3 (b)",
    "yokokawa-1984-t1-3b": "3-b Al2O3 + SiC (b)",
    "yokokawa-1984-t1-4a": "4-a 2Al2O3 + 3SiO2 + 12C (a)",
    "yokokawa-1984-t1-4b": "4-b 3Al2O3−2SiO2+13C (M*) (a)",
    "yokokawa-1984-t1-4c": "4-c M + AF <5 mass % (a)",
    "yokokawa-1984-t1-4d": "4-d M + AF <10 mass % (a)",
    "yokokawa-1984-t1-4e": "4-e M + AF <20 mass % (a)",
    "yokokawa-1984-t1-4f": "4-f M + AF <50 mass % (a)",
}
EXPECTED_PRINTED_VALUES = {
    "yokokawa-1984-t1-1a": "Al4O4C; Table 1 holding scheme (b)",
    "yokokawa-1984-t1-1b": "Al2OC; Table 1 holding scheme (b)",
    "yokokawa-1984-t1-2a": "Al2O3 + 3C",
    "yokokawa-1984-t1-2b": "(Al2O3 + 3C) + SiC <5 mass %",
    "yokokawa-1984-t1-2c": "(Al2O3 + 3C) + Si3N4 <5 mass %",
    "yokokawa-1984-t1-2d": "(Al2O3 + 3C) + (Fe2O3 + 3C) <5 mass %",
    "yokokawa-1984-t1-2e": "(Al2O3 + 3C) + (Fe2O3 + 3C) <10 mass %",
    "yokokawa-1984-t1-2f": "(Al2O3 + 3C) + (Fe2O3 + 3C) <20 mass %",
    "yokokawa-1984-t1-3a": "Al2O3 + Al4C3",
    "yokokawa-1984-t1-3b": "Al2O3 + SiC",
    "yokokawa-1984-t1-4a": "2Al2O3 + 3SiO2 + 12C",
    "yokokawa-1984-t1-4b": "3Al2O3−2SiO2+13C (M*)",
    "yokokawa-1984-t1-4c": "M + AF <5 mass %",
    "yokokawa-1984-t1-4d": "M + AF <10 mass %",
    "yokokawa-1984-t1-4e": "M + AF <20 mass %",
    "yokokawa-1984-t1-4f": "M + AF <50 mass %",
}
EXPECTED_COMPOSITION_DEFINITION = (
    "M denotes mixture of (3Al2O3−2SiO2+13C). AF; mixture of "
    "(0.5Al2O3+0.5Fe2O3+3C)"
)
EXPECTED_M_COMPOSITION_DEFINITION = "M denotes mixture of (3Al2O3−2SiO2+13C)."
EXPECTED_INITIAL_COMPOSITION_QUOTES = {
    "yokokawa-1984-t1-1a": (
        "The sample was contaminated by a small amount of α-alumina; this was "
        "roughly evaluated as several per cent from the peak height ratio of "
        "appropriate diffraction lines."
    ),
    "yokokawa-1984-t1-1b": (
        "This sample was of a solid solution with a few per cent of SiC and AlN, "
        "and its crystal structure is of type (high temperature normal 2H "
        "structure). In addition to solutes of SiC and AlN, the sample was found "
        "from X-ray diffractometry to contain a small amount of Al4Si2C5 and "
        "graphite."
    ),
    "yokokawa-1984-t1-2a": (
        "In the latter case, the mole ratio of m(Al2O3)/m(C)=1/3 was adopted."
    ),
    "yokokawa-1984-t1-2b": (
        "In the latter case, the mole ratio of m(Al2O3)/m(C)=1/3 was adopted."
    ),
    "yokokawa-1984-t1-2c": (
        "In the latter case, the mole ratio of m(Al2O3)/m(C)=1/3 was adopted."
    ),
    "yokokawa-1984-t1-2d": (
        "In the latter case, the mole ratio of m(Al2O3)/m(C)=1/3 was adopted."
    ),
    "yokokawa-1984-t1-2e": (
        "In the latter case, the mole ratio of m(Al2O3)/m(C)=1/3 was adopted, and "
        "effects of additives such as (Fe2O3+3C), Si3N4 and SiC in 5 mass % were "
        "also examined; for the case of iron oxide addition, measurements were "
        "made on two additional samples containing 10 and 20 mass % of (Fe2O3+3C), "
        "respectively."
    ),
    "yokokawa-1984-t1-2f": (
        "In the latter case, the mole ratio of m(Al2O3)/m(C)=1/3 was adopted, and "
        "effects of additives such as (Fe2O3+3C), Si3N4 and SiC in 5 mass % were "
        "also examined; for the case of iron oxide addition, measurements were "
        "made on two additional samples containing 10 and 20 mass % of (Fe2O3+3C), "
        "respectively."
    ),
    "yokokawa-1984-t1-3a": (
        "The mole ratio of oxide to carbide was chosen as m(Al2O3)/m(Al4C3)=1, "
        "and m(Al2O3)/m(SiC)=1/3."
    ),
    "yokokawa-1984-t1-3b": (
        "The mole ratio of oxide to carbide was chosen as m(Al2O3)/m(Al4C3)=1, "
        "and m(Al2O3)/m(SiC)=1/3."
    ),
    "yokokawa-1984-t1-4a": (
        "We measured also on mixtures of alumina, silica (or mullite), iron oxide "
        "and carbon; the mole ratio of oxide to carbon was fixed so that m(O)=m(C)."
    ),
    "yokokawa-1984-t1-4b": (
        "Mixture of mullite and carbon (3Al2O3 · 2SiO2 +13C) showed also the two "
        "stage volatilization."
    ),
}
EXPECTED_INITIAL_COMPOSITION_REASONS = {
    "yokokawa-1984-t1-1a": "The collected Al4O4C crystals contained an unquantified several-percent alpha-alumina impurity.",
    "yokokawa-1984-t1-1b": "The Al2OC solid solution contains unquantified SiC, AlN, Al4Si2C5, and graphite.",
    "yokokawa-1984-t1-2b": "The SiC addition is reported only as <5 mass%, so the full starting inventory is not unique.",
    "yokokawa-1984-t1-2c": "The Si3N4 addition is bounded below 5 mass%, so the starting inventory is not unique.",
    "yokokawa-1984-t1-2d": "The (Fe2O3 + 3C) addition is bounded below 5 mass%, so the starting inventory is not unique.",
    "yokokawa-1984-t1-2e": "The (Fe2O3 + 3C) addition is bounded in Table 1 and stated as 10 mass% in the Experimental section.",
    "yokokawa-1984-t1-2f": "The (Fe2O3 + 3C) addition is bounded in Table 1 and stated as 20 mass% in the Experimental section.",
    "yokokawa-1984-t1-4c": "The AF addition is reported only as a mass-percent bound, so the starting inventory is not unique.",
    "yokokawa-1984-t1-4d": "The AF addition is reported only as a mass-percent bound, so the starting inventory is not unique.",
    "yokokawa-1984-t1-4e": "The AF addition is reported only as a mass-percent bound, so the starting inventory is not unique.",
    "yokokawa-1984-t1-4f": "The AF addition is reported only as a mass-percent bound, so the starting inventory is not unique.",
}


def test_table1_values_are_retained() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    observations = document["species"]["unknown"]["observations"]
    actual = {
        observation["observation_id"]: observation["values"]["mass_loss_fraction"]
        for observation in observations
        if observation["values"].get("quantity") == "mass_loss_fraction"
    }
    assert actual == EXPECTED
    assert len(observations) == 16
    for observation_id, (scheme, initial, final) in EXPECTED_MASSES.items():
        values = next(row["values"] for row in observations if row["observation_id"] == observation_id)
        assert values["holding_scheme_as_printed"] == scheme
        assert values["initial_mass_mg_as_printed"] == initial
        assert values["final_mass_mg_as_printed"] == final
        assert "weight_change_scheme_as_printed" not in values
    for observation_id, expected in EXPECTED_SERIES_4.items():
        values = next(row["values"] for row in observations if row["observation_id"] == observation_id)
        sample_id, temperature, initial, final, ratio = expected
        assert values["sample_id"] == sample_id
        assert values["T_K"] == temperature
        assert values["temperature_as_printed"] == f"{temperature} K"
        assert values["initial_mass_mg_as_printed"] == initial
        assert values["final_mass_mg_as_printed"] == final
        assert values["final_ratio_as_printed"] == ratio
    assert document["fidelity_samples"][0]["value"] == "0.711"
    assert document["fidelity_samples"][1]["value"] == "0.86"

    experiments = {row["experiment_id"]: row for row in document["experiments"]}
    assert tuple(experiments) == EXPECTED_EXPERIMENTS
    bench = document["benches"][0]
    assert bench["apparatus_family"]["quote"] == (
        "Measurements were made with a thermo-analyzer of Mettler (No. 195)."
    )
    assert bench["apparatus_family"]["image_crop_sha256"] == P190_CROP
    assert bench["heating_method"]["state"]["value"] == (
        "Tungsten heating element fabricated in a hexagonal tube"
    )
    assert bench["heating_method"]["quote"] == (
        "A heating element of tungsten fabricated in a hexagonal tube form."
    )
    assert bench["heating_method"]["image_crop_sha256"] == P190_CROP
    assert bench["method"]["state"]["value"] == "thermogravimetric analysis"
    assert bench["method"]["quote"] == (
        "Table 1 Summaries of thermogravimetric results"
    )
    other_facts = {fact["name"]: fact["value"] for fact in bench["other_facts"]}
    assert other_facts["heating_rate"]["state"]["value"]["point"] == "4"
    assert other_facts["heating_rate"]["quote"] == (
        "The heating rate was fixed at 4 K/min throughout the experiments."
    )
    assert other_facts["heating_rate"]["image_crop_sha256"] == P191_THERMAL_CROP
    assert bench["gauges"]["pressure"]["quote"] == (
        "The sensor of pressure is placed in a cold zone between the high temperature "
        "furnace and the evacuating system, and is, therefore, insensitive to the "
        "recondensable vapor species."
    )
    assert bench["gauges"]["pressure"]["image_crop_sha256"] == P191_THERMAL_CROP
    assert bench["temperature_calibration"]["method"]["state"]["tag"] == "unknown"
    assert bench["temperature_calibration"]["method"]["state"]["reason"] == (
        "not_published"
    )
    dta_reference = bench["temperature_measurement"][
        "differential_thermal_analysis_reference"
    ]
    assert dta_reference["state"]["value"] == "graphite powder"
    assert dta_reference["quote"] == (
        "Use was made of graphite powder as the reference for DTA measurements."
    )
    assert dta_reference["image_crop_sha256"] == P191_THERMAL_CROP
    assert bench["temperature_measurement"]["sensor"]["quote"] == (
        "This rod was also used as a part of thermocouples for measuring temperature "
        "as well as DTA output between sample and reference; the other parts of "
        "thermocouples made of tungsten wire were welded to two, separate, holding "
        "plates."
    )
    assert bench["temperature_measurement"]["sensor"]["image_crop_sha256"] == P190_CROP
    for observation, experiment_id in zip(observations, EXPECTED_EXPERIMENTS):
        assert observation["experiment"] == experiment_id
        experiment = experiments[experiment_id]
        assert experiment["method"] == "tga"
        sample = experiment["sample"]
        assert sample["composition_role"]["value"] == "initial_charge_only"
        assert sample["composition_role"]["quote"] == "ratio (W_1 - W_f)/W_1"
        assert sample["composition_role"]["image_crop_sha256"] == P191_TABLE1_CROP
        printed = sample["printed_composition"]
        assert printed["state"]["tag"] == "value"
        assert printed["state"]["value"] == EXPECTED_PRINTED_VALUES[experiment_id]
        assert printed["quote"] == EXPECTED_PRINTED_QUOTES[experiment_id]
        assert printed["image_crop_sha256"] == P191_TABLE1_CROP
        assert printed["locator"]["page"] == 5
        assert printed["locator"]["pdf_page_index"] == 4
        assert sample["container"]["state"]["tag"] == "value"
        if experiment_id.endswith(("1a", "1b", "2a", "2b", "2c", "2d", "2e", "2f", "3a", "3b")):
            assert sample["container"]["quote"] == (
                "In the latter scheme of holding sample, samples were loaded into a "
                "graphite crucible which was placed on a tungsten plate."
            )
        else:
            assert sample["container"]["quote"] == (
                "In the former, samples were loaded into an alumina crucible that was "
                "placed in a tungsten crucible."
            )
        assert sample["container"]["image_crop_sha256"] == P191_THERMAL_CROP
        if experiment_id == "yokokawa-1984-t1-1a":
            assert sample["form"]["state"]["value"] == (
                "Needle-like Al4O4C crystals collected from reaction products"
            )
            assert sample["form"]["quote"] == (
                "We collected needle-like crystals of Al4O4C out of the reaction products."
            )
        else:
            assert sample["form"]["state"]["value"] == (
                "Sample measured without pelletization; particle form not specified"
            )
            assert sample["form"]["quote"] == (
                "Measurements were made without any pelletization of sample with the aims described in Introduction."
            )
        assert sample["form"]["image_crop_sha256"] == P190_CROP
        assert experiment["pressure_environment"]["sweep_gas"]["state"]["tag"] == "unknown"
        assert experiment["pressure_environment"]["total_pressure_Pa"]["state"]["tag"] == "unknown"
        assert experiment["pressure_environment"]["sweep_gas"]["state"]["reason"] == (
            "The paper reports vacuum but no sweep-gas species."
        )
        assert experiment["pressure_environment"]["sweep_gas"]["quote"] == (
            "Measurements were made in vacuum."
        )
        assert experiment["pressure_environment"]["sweep_gas"]["image_crop_sha256"] == (
            P191_THERMAL_CROP
        )
        assert experiment["pressure_environment"]["regime"]["regime_class"]["tag"] == "unknown"
        assert experiment["apparatus"]["geometry"]["orifice_diameter_m"]["state"]["tag"] == "unknown"
        assert experiment["apparatus"]["geometry"]["orifice_diameter_m"]["state"]["reason"] == (
            "not_published"
        )
        assert experiment["thermal_schedule"]["total_duration_s"]["state"]["tag"] == "unknown"
        assert experiment["thermal_schedule"]["total_duration_s"]["state"]["reason"] == (
            "not_published"
        )
        assert experiment["thermal_schedule"]["total_duration_s"]["locator"]["note"] == (
            "The paper reports the heating rate but no run duration or temperature interval for the full ramp."
        )
        assert experiment["conditions"]["temperature_K"]["state"]["tag"] == "unknown"
        assert experiment["conditions"]["temperature_K"]["state"]["reason"] == (
            "A fixed temperature is not stated for the ramped experiments; row event temperatures are retained on the observations."
        )
        assert experiment["thermal_schedule"]["method"]["quote"] == (
            "The heating rate was fixed at 4 K/min throughout the experiments."
        )
        assert sample["surface_area_m2"]["state"]["tag"] == "unknown"
        assert sample["surface_area_m2"]["state"]["reason"]
        if experiment_id in EXPECTED_COMPOSITIONS:
            composition = sample["initial_composition"]["state"]["value"]
            assert composition["basis"] == "printed_formula_stoichiometry"
            assert composition["amount_basis"] == "mol_inventory"
            assert tuple(tuple(item) for item in composition["components"]) == (
                EXPECTED_COMPOSITIONS[experiment_id]
            )
            assert composition["proxy_flag"] == "initial_charge_only"
            assert sample["initial_composition"]["quote"] == (
                EXPECTED_INITIAL_COMPOSITION_QUOTES[experiment_id]
            )
            initial_locator = sample["initial_composition"]["locator"]
            if experiment_id == "yokokawa-1984-t1-4b":
                assert initial_locator["page"] == 8
                assert initial_locator["pdf_page_index"] == 7
                assert sample["initial_composition"]["image_crop_sha256"] == (
                    P194_MULLITE_CROP
                )
            else:
                assert initial_locator["page"] == 4
                assert initial_locator["pdf_page_index"] == 3
                assert sample["initial_composition"]["image_crop_sha256"] == P190_CROP
        if experiment_id.endswith(("4b", "4c", "4d", "4e", "4f")):
            definition = sample["composition_definition_as_printed"]
            expected_definition = (
                EXPECTED_M_COMPOSITION_DEFINITION
                if experiment_id.endswith("4b")
                else EXPECTED_COMPOSITION_DEFINITION
            )
            assert definition["quote"] == expected_definition
            assert definition["image_crop_sha256"] == P191_TABLE1_CROP
        if experiment_id not in EXPECTED_COMPOSITIONS:
            unknown = sample["initial_composition"]["state"]
            assert unknown["tag"] == "unknown"
            assert unknown["reason"] == EXPECTED_INITIAL_COMPOSITION_REASONS[
                experiment_id
            ]
            if experiment_id in EXPECTED_INITIAL_COMPOSITION_QUOTES:
                assert sample["initial_composition"]["quote"] == (
                    EXPECTED_INITIAL_COMPOSITION_QUOTES[experiment_id]
                )
                assert sample["initial_composition"]["image_crop_sha256"] == P190_CROP
                assert sample["initial_composition"]["locator"]["page"] == 4
                assert sample["initial_composition"]["locator"]["pdf_page_index"] == 3


def test_isolated_migration_preserves_values_species_phase_and_temperature() -> None:
    migrator = Migrator(root=ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    result = migrator.result
    assert len(result.observations) == 16
    assert not result.validation.hard_issues
    assert not result.registry_issues

    by_source_id = {
        observation.observation_id.rsplit("::", 1)[-1]: observation
        for observation in result.observations.values()
    }
    for source_id, expected_value in EXPECTED.items():
        record = by_source_id[source_id]
        experiment = result.experiments[record.experiment_id]
        assert experiment.method.is_value
        assert experiment.method.value is MethodToken.TGA
        assert experiment.sample.container is not None
        assert experiment.sample.container.state.is_value
        assert experiment.conditions["temperature_K"].state.is_unknown
        assert experiment.pressure_environment.total_pressure_Pa.state.is_unknown
        assert experiment.pressure_environment.sweep_gas.state.is_unknown
        assert experiment.thermal_schedule.total_duration_s.state.is_unknown
        local_experiment_id = record.experiment_id.rsplit("::", 1)[-1]
        initial_composition = experiment.sample.initial_composition
        assert initial_composition is not None
        if local_experiment_id in EXPECTED_COMPOSITIONS:
            assert initial_composition.state.is_value
            assert tuple(
                (component, str(amount))
                for component, amount in initial_composition.state.value.components
            ) == EXPECTED_COMPOSITIONS[local_experiment_id]
        else:
            assert initial_composition.state.is_unknown
        if source_id.endswith(("r03_c06", "r04_c06")):
            assert not record.identity.species.phase.is_unknown
            assert record.identity.species.phase.value.value == "cr"
        else:
            assert record.identity.species.phase.is_unknown
        assert record.identity.quantity.value is Quantity.MASS_LOSS_FRACTION
        assert record.identity.species.formula == "unknown"
        assert record.evidence.class_.value is EvidenceClass.MEASURED_TABULATED
        assert record.value.kind is ValueKind.POINT
        assert str(record.value.point) == expected_value
        condition = record.point_conditions["temperature_K"]
        assert condition.locator is not None
        if source_id in EXPECTED_MASSES:
            assert not condition.state.is_value
            assert not record.identity.temperature_K.is_value
        else:
            assert condition.state.is_value
            expected_temperature = {
                "yokokawa_1984_table1_series_a_event_mass_loss_fraction": "1908",
                "yokokawa_1984_table1_series_b_event_mass_loss_fraction": "1908",
                "yokokawa_1984_table1_series_c_event_mass_loss_fraction": "1898",
                "yokokawa_1984_table1_series_d_event_mass_loss_fraction": "1853",
                "yokokawa_1984_table1_series_e_event_mass_loss_fraction": "1813",
                "yokokawa_1984_table1_series_f_event_mass_loss_fraction": "1913",
            }[source_id]
            assert str(condition.state.value) == expected_temperature
            assert record.identity.temperature_K.is_value
            assert str(record.identity.temperature_K.value) == expected_temperature
        assert record.value.point is not None
        assert record.value.point >= Decimal("0")
        assert record.value.point <= Decimal("1")

    assert by_source_id["yokokawa_1984_table1_series_a_event_mass_loss_fraction"].point_conditions["temperature_K"].state.value == Decimal("1908")
