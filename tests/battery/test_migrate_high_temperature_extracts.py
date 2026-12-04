from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import simulator.battery.migrate as migrate_module
from simulator.battery.enums import (
    AdmissionStatus,
    EvidenceClass,
    NoticeKind,
    Quantity,
    ValueKind,
)
from tools.validate_literature_extracts import check_all_fidelity_samples_match


_REPO_ROOT = Path(__file__).resolve().parents[2]
_TARGET_SIDS = (
    "kems-015-hashimoto-1983",
    "kems-022-demaria-1971",
    "kems-027-plante-hastie-1983",
    "wimpenny-2019-zn-isotope-evaporation-extreme-t",
    "nakano-hashimoto-2020-bubbles-to-chondrites-i",
    "kems-031-halwax-2024",
    "kems-133-costa-2017",
    "kems-023-demaria-1973",
    "kems-025-markova-1983",
    "kems-007-costa-2015",
)


@pytest.fixture(scope="module")
def migrated_targets():
    extract_dir = _REPO_ROOT / "data" / "literature" / "extracts"
    extracts = [extract_dir / f"{sid}.yaml" for sid in _TARGET_SIDS]
    with patch.object(migrate_module, "discover_extracts", return_value=extracts):
        migrator = migrate_module.Migrator(root=_REPO_ROOT)
        migrator.migrate_extracts()
        migrator.finalize()
    return migrator.result


@pytest.fixture(scope="module")
def crown_high_t_migrated():
    extract_dir = _REPO_ROOT / "data" / "literature" / "extracts"
    extracts = [
        extract_dir / "kems-029-yakovlev-shornikov-2011.yaml",
        extract_dir / "yakovlev-2024-cai-vaporization.yaml",
    ]
    with patch.object(migrate_module, "discover_extracts", return_value=extracts):
        migrator = migrate_module.Migrator(root=_REPO_ROOT)
        migrator.migrate_extracts()
        migrator.finalize()
    return migrator.result


def _source_observations(result, source_id: str):
    return [
        observation
        for observation in result.observations.values()
        if observation.source_id == source_id
    ]


def _assert_printed_point(
    result,
    *,
    source_id: str,
    id_fragment: str,
    temperature_K: str,
    value: str,
) -> None:
    observations = [
        observation
        for observation in _source_observations(result, source_id)
        if id_fragment in observation.observation_id
        and observation.value.kind is ValueKind.POINT
        and observation.value.point == Decimal(value)
    ]
    assert observations, (source_id, id_fragment, temperature_K, value)
    point = observations[0]
    temperature = point.point_conditions["temperature_K"]
    assert temperature.state.is_value
    assert temperature.state.value == Decimal(temperature_K)
    assert temperature.locator is not None


def test_yield_table_items_recognizes_numeric_mass_loss_runs() -> None:
    runs = [
        {"Tmax_C": 2183, "mass_loss_wt_pct": 97.4},
        {"Tmax_C": 2928, "mass_loss_wt_pct": "?"},
    ]
    assert migrate_module._yield_table_items({"runs": runs}) == ("runs", runs)
    assert migrate_module._yield_table_items(
        {"runs": [{"Tmax_C": 2183, "mass_loss_wt_pct": "?"}]}
    ) == (None, None)
    assert migrate_module._yield_table_items(
        {"runs": [{"T_C": 1700, "FeO_wt_pct": 27.92}]}
    ) == (None, None)


@pytest.mark.parametrize(
    ("source_id", "id_fragment", "temperature_K", "value"),
    [
        (
            "kems-015-hashimoto-1983",
            "hashimoto_1983_table3_residue_composition_series::T=1973.15:row=c7",
            "1973.15",
            "15.53",
        ),
        (
            "kems-022-demaria-1971",
            "demaria_1971_o_atomic_psat_table5::T=2015.0:row=12022",
            "2015.0",
            "0.0093219",
        ),
        (
            "wimpenny-2019-zn-isotope-evaporation-extreme-t",
            "wimpenny_2019_table1_experimental_zn_rows::rhyolite-soil-1::T=2073.15",
            "2073.15",
            "0.3",
        ),
        (
            "kems-133-costa-2017",
            "costa_2017_solidus",
            "2050.0",
            "2050.0",
        ),
        (
            "kems-025-markova-1983",
            "markova_1983_fe_psat_figs_figure_only::T=1984.47",
            "1984.47",
            "0.9110692037171052631578947367",
        ),
        (
            "kems-007-costa-2015",
            "costa_2015_fe_partial_pressure_ir_digitized::T=2014.83",
            "2014.83",
            "1.214395462383",
        ),
    ],
)
def test_existing_high_temperature_points_keep_printed_value_and_temperature(
    migrated_targets, source_id, id_fragment, temperature_K, value
) -> None:
    _assert_printed_point(
        migrated_targets,
        source_id=source_id,
        id_fragment=id_fragment,
        temperature_K=temperature_K,
        value=value,
    )


@pytest.mark.parametrize(
    ("source_id", "id_fragment", "temperature_K", "value"),
    [
        (
            "kems-023-demaria-1973",
            "demaria_1973_na_psat_table1_quoted_demaria_1971::T=1300.0:row=12065",
            "1300.0",
            "0.0004053",
        ),
        (
            "kems-023-demaria-1973",
            "demaria_1973_tio_psat_table1_quoted_demaria_1971::T=2100.0:row=12065",
            "2100.0",
            "0.00911925",
        ),
        (
            "kems-133-costa-2017",
            "costa_2017_solidus",
            "2050.0",
            "2050.0",
        ),
    ],
)
def test_printed_approximate_points_keep_value_temperature_and_qualifier(
    migrated_targets, source_id, id_fragment, temperature_K, value
) -> None:
    observations = [
        observation
        for observation in _source_observations(migrated_targets, source_id)
        if id_fragment in observation.observation_id
        and observation.value.kind is ValueKind.POINT
        and observation.value.point == Decimal(value)
    ]
    assert len(observations) == 1, (source_id, id_fragment, value)
    observation = observations[0]
    assert observation.value.approximate is True
    temperature = observation.point_conditions["temperature_K"]
    assert temperature.state.is_value
    assert temperature.state.value == Decimal(temperature_K)
    assert temperature.locator is not None


def test_demaria_table4_points_keep_printed_values_and_temperatures(migrated_targets) -> None:
    observations = _source_observations(migrated_targets, "kems-022-demaria-1971")
    table4 = [
        observation
        for observation in observations
        if (
            "demaria_1971_al2o_psat_table4" in observation.observation_id
            or "demaria_1971_alo_psat_table4" in observation.observation_id
        )
        and observation.value.kind is ValueKind.POINT
    ]
    assert len(table4) == 20
    for observation in table4:
        assert observation.identity.quantity.is_value
        assert observation.identity.quantity.value is Quantity.P_PARTIAL
        assert observation.evidence.class_.is_value
        assert observation.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
        assert observation.admission.status is AdmissionStatus.ADMITTED
        temperature = observation.point_conditions["temperature_K"]
        assert temperature.state.is_value
        assert temperature.locator is not None
    alo_points = [
        observation
        for observation in table4
        if "demaria_1971_alo_psat_table4" in observation.observation_id
    ]
    assert len(alo_points) == 6
    assert {point.identity.species.formula for point in alo_points} == {"AlO"}
    _assert_printed_point(
        migrated_targets,
        source_id="kems-022-demaria-1971",
        id_fragment="demaria_1971_al2o_psat_table4::T=2060.0",
        temperature_K="2060.0",
        value="0.00051371775",
    )
    _assert_printed_point(
        migrated_targets,
        source_id="kems-022-demaria-1971",
        id_fragment="demaria_1971_alo_psat_table4::T=2320.0",
        temperature_K="2320.0",
        value="0.10639125",
    )


def test_demaria_in_band_rows_have_thirty_points_and_twelve_context_rows(
    migrated_targets,
) -> None:
    observations = _source_observations(migrated_targets, "kems-022-demaria-1971")
    rows = []
    for observation in observations:
        if not any(
            fragment in observation.observation_id
            for fragment in (
                "demaria_1971_al2o_psat_table4",
                "demaria_1971_alo_psat_table4",
                "demaria_1971_o_atomic_psat_table5",
                "demaria_1971_sio2_sio_o2_equilibrium_table7",
                "demaria_1971_alo_al_o_kp_table8",
            )
        ):
            continue
        temperature = observation.point_conditions["temperature_K"]
        assert temperature.state.is_value
        assert temperature.locator is not None
        if Decimal("1950") <= temperature.state.value <= Decimal("2473"):
            rows.append(observation)

    assert len(rows) == 42
    points = [observation for observation in rows if observation.value.kind is ValueKind.POINT]
    context = [observation for observation in rows if observation.value.kind is not ValueKind.POINT]
    assert len(points) == 30
    assert len(context) == 12
    assert all(
        observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.P_PARTIAL
        and observation.evidence.class_.is_value
        and observation.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
        and observation.admission.status is AdmissionStatus.ADMITTED
        for observation in points
    )
    assert all(observation.value.kind is ValueKind.UNAVAILABLE for observation in context)
    assert all(not observation.identity.quantity.is_value for observation in context)

    expected_temperatures = {
        "demaria_1971_al2o_psat_table4": (
            "2060", "2104", "2125", "2146", "2180", "2183", "2194",
            "2270", "2290", "2360", "2395", "2425", "2465",
        ),
        "demaria_1971_alo_psat_table4": ("2320", "2360", "2395", "2425", "2465"),
        "demaria_1971_o_atomic_psat_table5": (
            "2015", "2060", "2104", "2146", "2162", "2194", "2270",
            "2320", "2360", "2395", "2425", "2465",
        ),
        "demaria_1971_sio2_sio_o2_equilibrium_table7": (
            "1990", "2035", "2060", "2060", "2080", "2120", "2150", "2170",
        ),
        "demaria_1971_alo_al_o_kp_table8": ("2360", "2395", "2425", "2465"),
    }
    expected_counts = {
        "demaria_1971_al2o_psat_table4": 13,
        "demaria_1971_alo_psat_table4": 5,
        "demaria_1971_o_atomic_psat_table5": 12,
        "demaria_1971_sio2_sio_o2_equilibrium_table7": 8,
        "demaria_1971_alo_al_o_kp_table8": 4,
    }
    for fragment, expected in expected_temperatures.items():
        matching = [
            observation
            for observation in rows
            if fragment in observation.observation_id
        ]
        actual = sorted(
            observation.point_conditions["temperature_K"].state.value
            for observation in matching
        )
        assert actual == sorted(Decimal(value) for value in expected), fragment
        assert len(matching) == expected_counts[fragment], fragment


def test_demaria_atomic_oxygen_points_use_smales_catalogue_composition(
    migrated_targets,
) -> None:
    oxygen = [
        observation
        for observation in _source_observations(
            migrated_targets, "kems-022-demaria-1971"
        )
        if "demaria_1971_o_atomic_psat_table5" in observation.observation_id
    ]
    assert len(oxygen) == 13
    expected_sources = {
        "12022": "smales_1971_apollo_12022_bulk_composition_tables1_2_3",
        "12065": "smales_1971_apollo_12065_bulk_composition_tables1_2_3",
    }
    for observation in oxygen:
        assert observation.value.kind is ValueKind.POINT
        assert observation.identity.quantity.value is Quantity.P_PARTIAL
        assert observation.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
        assert observation.admission.status is AdmissionStatus.ADMITTED
    _assert_smales_catalogue_composition(oxygen, expected_sources)


def test_demaria_table4_points_use_sample_smales_catalogue_composition(
    migrated_targets,
) -> None:
    table4 = [
        observation
        for observation in _source_observations(
            migrated_targets, "kems-022-demaria-1971"
        )
        if (
            "demaria_1971_al2o_psat_table4" in observation.observation_id
            or "demaria_1971_alo_psat_table4" in observation.observation_id
        )
        and observation.value.kind is ValueKind.POINT
    ]
    assert len(table4) == 20
    expected_sources = {
        "12022": "smales_1971_apollo_12022_bulk_composition_tables1_2_3",
        "12065": "smales_1971_apollo_12065_bulk_composition_tables1_2_3",
    }
    for observation in table4:
        assert observation.identity.quantity.value is Quantity.P_PARTIAL
        assert observation.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
        assert observation.admission.status is AdmissionStatus.ADMITTED
    _assert_smales_catalogue_composition(table4, expected_sources)


def _assert_smales_catalogue_composition(observations, expected_sources) -> None:
    for observation in observations:
        composition = observation.identity.composition
        assert composition is not None and composition.is_value
        assert composition.value.proxy_flag == "composition_from_sample_catalog"
        assert "depleted residue" in composition.value.analysis_selection_rule
        sample = next(
            sample
            for sample in expected_sources
            if f":row={sample}" in observation.observation_id
        )
        assert expected_sources[sample] in composition.value.proxy_source
        assert any(
            notice.kind is NoticeKind.COMPOSITION_FROM_SAMPLE_CATALOG
            for notice in observation.notices
        )


def test_demaria_context_rows_keep_unmapped_thermochemistry_reasons() -> None:
    extract = yaml.safe_load(
        (_REPO_ROOT / "data/literature/extracts/kems-022-demaria-1971.yaml").read_text()
    )
    species = extract["species"]
    table7 = species["SiO2"]["observations"][0]["values"]
    table8 = species["AlO"]["observations"][1]["values"]
    assert table7["condensed_phase"] == "lunar_basalt_melt"
    assert table8["condensed_phase"] == "lunar_basalt_melt"
    expected_method = "third_law_kems"
    assert table7["method_class"] == expected_method
    assert table7["evidence_class"] == "authors_third_law_from_this_work_pressures"
    assert "no current quantity token fits" in table7["context_note"].casefold()
    assert table8["method_class"] == expected_method
    assert table8["evidence_class"] == "authors_third_law_from_this_work_pressures"
    assert "no current quantity token fits kp" in table8["context_note"].casefold()
    table4 = species["Al2O"]["observations"][0]["values"]
    assert "Only intermediate-range data included by authors" in table4[
        "reliability_note"
    ]
    alo_table4 = species["AlO"]["observations"][0]["values"]
    assert "AlO NAA points mostly final-range" in alo_table4["reliability_note"]
    oxygen = species["O"]["observations"][0]["values"]
    assert oxygen["evidence_class"] == "authors_this_work"
    assert oxygen["condensed_phase"] == "lunar_basalt_melt"


def test_hashimoto_geometry_is_not_residue_composition(migrated_targets) -> None:
    geometry = [
        observation
        for observation in _source_observations(
            migrated_targets, "kems-015-hashimoto-1983"
        )
        if observation.observation_id.endswith(
            "hashimoto_1983_fe_fcmas_free_evap_geometry"
        )
    ]
    assert len(geometry) == 1
    quantity = geometry[0].identity.quantity
    assert (
        not quantity.is_value
        or quantity.value is not Quantity.RESIDUE_COMPONENT_COMPOSITION
    )


def test_plante_hastie_exact_aliases_keep_printed_gas_species(migrated_targets) -> None:
    points = [
        observation
        for observation in _source_observations(
            migrated_targets, "kems-027-plante-hastie-1983"
        )
        if "plante_hastie_1983_fig19_" in observation.observation_id
        and observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.P_PARTIAL
        and observation.value.kind is ValueKind.POINT
    ]
    assert len(points) == 25
    assert {point.identity.species.formula for point in points} == {
        "CsBO2",
        "LiBO2",
        "NaBO2",
    }


def test_nakano_numeric_runs_emit_stable_mass_loss_points(migrated_targets) -> None:
    observations = _source_observations(
        migrated_targets, "nakano-hashimoto-2020-bubbles-to-chondrites-i"
    )
    points = [
        observation
        for observation in observations
        if "nakano_2020_mass_loss_selected_runs::T=" in observation.observation_id
        and observation.value.kind is ValueKind.POINT
    ]
    assert len(points) == 8
    assert len({observation.observation_id for observation in points}) == 8
    assert sum(point.identity.species.formula == "Lsil" for point in points) == 5
    assert sum(point.identity.species.formula == "Allende" for point in points) == 3
    for observation in points:
        assert observation.identity.quantity.is_value
        assert observation.identity.quantity.value is Quantity.MASS_LOSS_FRACTION
        assert observation.identity.species.formula in {"Lsil", "Allende"}
        assert observation.point_conditions["heating_duration_s"].state.is_value
        assert observation.point_conditions["heating_duration_s"].locator is not None
        basis = observation.provenance["printed_run_basis"]
        assert basis["material"] == observation.identity.species.formula
        assert basis["temperature_basis"] == "Tmax"
        assert basis["heating_duration_s"] == observation.point_conditions[
            "heating_duration_s"
        ].state.value
        assert basis["mass_loss_basis"].startswith(
            "Mass loss includes sample, Re wire, and graphite disk"
        )
        temperature = observation.point_conditions["temperature_K"]
        assert temperature.state.is_value
        assert temperature.state.value == observation.identity.temperature_K.value
        assert temperature.locator is not None
    _assert_printed_point(
        migrated_targets,
        source_id="nakano-hashimoto-2020-bubbles-to-chondrites-i",
        id_fragment="nakano_2020_mass_loss_selected_runs::T=2456.15",
        temperature_K="2456.15",
        value="0.974",
    )


def test_nakano_run_conditions_keep_located_initial_charges_and_green_values(
    migrated_targets,
) -> None:
    source_id = "nakano-hashimoto-2020-bubbles-to-chondrites-i"
    extract = yaml.safe_load(
        (_REPO_ROOT / "data/literature/extracts" / f"{source_id}.yaml").read_text()
    )
    raw = next(
        observation
        for observation in extract["species"]["SiO2"]["observations"]
        if observation["observation_id"] == "nakano_2020_mass_loss_selected_runs"
    )
    values = raw["values"]
    crop_p3 = "93b02e9f9abde7f62d75aeb7bbd068b4b058424fb6c4e70b0760b2027ee88bdc"
    bench = extract["benches"][0]
    assert bench["apparatus_family"]["locator"]["page"] == 3
    assert bench["apparatus_family"]["locator"]["pdf_page_index"] == 2
    assert bench["method"]["state"]["value"] == (
        "cw-CO2 laser heating with inert-gas cooling"
    )
    assert bench["method"]["locator"]["page"] == 3
    assert bench["method"]["locator"]["pdf_page_index"] == 2
    assert '"A cw-CO2 laser"' in bench["method"]["locator"]["note"]
    assert crop_p3 in bench["method"]["locator"]["note"]
    allende = next(
        experiment
        for experiment in extract["experiments"]
        if experiment["experiment_id"] == "allende-laser-boiling"
    )
    table1_locator = allende["sample"]["initial_composition"]["locator"]
    assert table1_locator["page"] == 2
    assert table1_locator["pdf_page_index"] == 1
    assert '"The bulk chemical compositions of starting materials (mol%)"' in (
        table1_locator["note"]
    )
    lsil = next(
        experiment
        for experiment in extract["experiments"]
        if experiment["experiment_id"] == "lsil-laser-boiling"
    )
    lsil_table1_locator = lsil["sample"]["initial_composition"]["locator"]
    assert lsil_table1_locator["page"] == 2
    assert lsil_table1_locator["pdf_page_index"] == 1
    orifice = bench["geometry"]["orifice_diameter_m"]
    assert orifice["state"] == {"tag": "unknown", "reason": "not_published"}
    assert crop_p3 in orifice["locator"]["note"]

    assert values["composition_role"]["value"] == "initial_charge_only"
    role_note = values["composition_role"]["locator"]["note"]
    assert (
        '"Using the two different, initial compositions in experiments"'
        in role_note
    )
    assert crop_p3 in role_note
    experiment = next(
        experiment
        for experiment in extract["experiments"]
        if experiment["experiment_id"] == "laser-boiling-series"
    )
    sample = experiment["sample"]
    assert "3 mm" in sample["form"]["state"]["value"]
    assert "2.3 mm" in sample["form"]["state"]["value"]
    assert (
        "adjusted for their shape and weight"
        in sample["form"]["locator"]["note"]
    )
    assert crop_p3 in sample["form"]["locator"]["note"]
    assert sample["container"]["state"] == {
        "tag": "unknown",
        "reason": "not_published",
    }
    assert crop_p3 in sample["container"]["locator"]["note"]
    pressure = experiment["pressure_environment"]
    pressure_note = pressure["total_pressure_Pa"]["locator"]["note"]
    assert '"total pressure of 0.3 bar (Ar 0.3 bar; H2 0.01 bar)"' in pressure_note
    assert crop_p3 in pressure_note
    assert pressure["sweep_gas"]["state"] == {
        "tag": "unknown",
        "reason": "not_representable_as_single_sweep_gas",
    }
    assert crop_p3 in pressure["sweep_gas"]["locator"]["note"]
    phase_note = raw["locator"]["note"]
    assert (
        '"After melting, the sample charge keeps its single rounded liquid body"'
        in phase_note
    )
    assert (
        "e8f02310730e5d4ec70556491d9139f213ba789dfd15890c3c8dca309361165e"
        in phase_note
    )
    apparatus = next(
        observation
        for observation in extract["species"]["SiO2"]["observations"]
        if observation["observation_id"]
        == "nakano_2020_apparatus_and_run_conditions"
    )
    assert "Re wire (0.5 mm in diameter)" in apparatus["locator"]["note"]
    assert crop_p3 in apparatus["locator"]["note"]

    expected_rows = (
        (114, "L200", "Lsil", 200, "0.3Ar + 0.01H2 bar", 2603, 14, 0.01480, 9.3),
        (115, "L200", "Lsil", 200, "0.3Ar + 0.01H2 bar", 2928, 20, 0.01407, "?"),
        (132, "L200", "Lsil", 200, "0.3Ar + 0.01H2 bar", 2183, 8, 0.01497, 97.4),
        (138, "L200", "Lsil", 200, "0.3Ar bar", 2799, 24, 0.01501, 104.0),
        (117, "L50", "Lsil", 50, "0.3Ar + 0.01H2 bar", 2613, 31, 0.01508, 32.7),
        (123, "L50", "Lsil", 50, "0.3Ar + 0.01H2 bar", 2695, 140, 0.01481, 41.9),
        (91, "A200", "Allende", 200, "0.3Ar + 0.01H2 bar", 2608, 8, 0.01437, 117.0),
        (103, "A50", "Allende", 50, "0.3Ar + 0.01H2 bar", 2177, 34, 0.01429, 23.1),
        (109, "A50", "Allende", 50, "0.3Ar + 0.01H2 bar", 2559, 417, 0.01419, 53.1),
    )
    actual_rows = tuple(
        (
            row["run"],
            row["group"],
            row["material"],
            row["laser_power_W"],
            row["ambient_gas"],
            row["Tmax_C"],
            row["heating_duration_s"],
            row["sample_initial_weight_g"],
            row["mass_loss_wt_pct"],
        )
        for row in values["runs"]
    )
    assert actual_rows == expected_rows

    expected_compositions = {
        "Lsil": (
            ("NaO0.5", "0.0182"),
            ("MgO", "0.3729"),
            ("AlO1.5", "0.0288"),
            ("SiO2", "0.4098"),
            ("KO0.5", "0.0068"),
            ("CaO", "0.0222"),
            ("TiO2", "0.0078"),
            ("CrO1.5", "0.0041"),
            ("MnO", "0.0046"),
            ("FeO", "0.1248"),
        ),
        "Allende": (
            ("NaO0.5", "0.0084"),
            ("MgO", "0.3519"),
            ("AlO1.5", "0.0340"),
            ("SiO2", "0.3282"),
            ("KO0.5", "0.0004"),
            ("CaO", "0.0247"),
            ("TiO2", "0.0010"),
            ("CrO1.5", "0.0039"),
            ("MnO", "0.0015"),
            ("FeO", "0.2460"),
        ),
    }
    for row in values["runs"]:
        composition = row["point_conditions"]["composition"]
        assert composition["state"]["tag"] == "value"
        composition_value = composition["state"]["value"]
        assert composition_value["basis"] == "printed_oxides"
        assert composition_value["amount_basis"] == "mole_fraction"
        assert tuple(
            tuple(component) for component in composition_value["components"]
        ) == expected_compositions[row["material"]]
        composition_note = composition["locator"]["note"]
        assert (
            '"The bulk chemical compositions of starting materials (mol%)"'
            in composition_note
        )
        assert (
            "6f6b06a94147a531629176b4b0fa48b03ce2bc78d6ccb81b98c9c854451423cd"
            in composition_note
        )
        row_locator = row["locator"]
        expected_page = 7 if row["run"] in {103, 109} else 6
        expected_crop = (
            "9208751eed492e680b4c33ebab2646b1760d24487d77131d1c246336152526c3"
            if expected_page == 7
            else "ba12e62a381a7dc68626274e0f620ec402752df493f26b8de5a28a66bf6bc7b6"
        )
        assert row_locator["page"] == expected_page
        assert row_locator["table"] == "2"
        assert row_locator["record"] == f"Run {row['run']}"
        assert expected_crop in row_locator["note"]
        assert f'Quote: Tmax cell "{row["Tmax_C"]}"' in row_locator["note"]
        assert (
            f'Heating Duration cell "{row["heating_duration_s"]}"'
            in row_locator["note"]
        )
        atmosphere = row["point_conditions"]["atmosphere"]
        assert atmosphere["state"]["value"] == row["ambient_gas"]
        assert atmosphere["locator"].get("page") in {3, 6}

    points = [
        observation
        for observation in _source_observations(migrated_targets, source_id)
        if "nakano_2020_mass_loss_selected_runs::T=" in observation.observation_id
        and observation.value.kind is ValueKind.POINT
    ]
    assert len(points) == 8
    for observation in points:
        composition = observation.point_conditions["composition"]
        assert composition.state.is_value
        assert composition.state.value.proxy_flag == "initial_charge_only"
        assert composition.locator.page == 2
        assert composition.locator.table == "1"
        temperature = observation.point_conditions["temperature_K"]
        duration = observation.point_conditions["heating_duration_s"]
        atmosphere = observation.point_conditions["atmosphere"]
        assert temperature.state.is_value and temperature.locator is not None
        assert duration.state.is_value and duration.locator is not None
        assert atmosphere.state.is_value and atmosphere.locator is not None
        identity_composition = observation.identity.composition
        assert identity_composition is not None and identity_composition.is_value
        assert identity_composition.value.proxy_flag == "initial_charge_only"
        assert tuple(
            (name, str(amount))
            for name, amount in composition.state.value.components
        ) == expected_compositions[observation.identity.species.formula]
        assert temperature.state.value == observation.identity.temperature_K.value

    migrated_experiment = next(
        experiment
        for experiment in migrated_targets.experiments.values()
        if experiment.experiment_id.endswith(
            "::experiment::laser-boiling-series"
        )
    )
    assert "3 mm" in migrated_experiment.sample.form.state.value
    assert "2.3 mm" in migrated_experiment.sample.form.state.value
    sample_mass = migrated_experiment.sample.mass_kg.state.value
    assert sample_mass.point == Decimal("0.000015")
    assert sample_mass.approximate is True
    assert migrated_experiment.sample.container.state.is_unknown
    assert migrated_experiment.sample.container.state.reason == "not_published"


def test_halwax_figure_only_pressures_have_no_numeric_points(migrated_targets) -> None:
    observations = _source_observations(migrated_targets, "kems-031-halwax-2024")
    assert not any(
        observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.P_PARTIAL
        and observation.value.kind is ValueKind.POINT
        for observation in observations
    )


def test_crown_high_t_markers_keep_values_pixels_and_conditions(
    crown_high_t_migrated,
) -> None:
    by_source = {
        source_id: [
            observation
            for observation in crown_high_t_migrated.observations.values()
            if observation.source_id == source_id
            and observation.value.kind is ValueKind.POINT
            and (
                "kems_029_fig" in observation.observation_id
                or "yakovlev_2024_fig" in observation.observation_id
            )
        ]
        for source_id in (
            "kems-029-yakovlev-shornikov-2011",
            "yakovlev-2024-cai-vaporization",
        )
    }
    assert len(by_source["kems-029-yakovlev-shornikov-2011"]) == 109
    assert len(by_source["yakovlev-2024-cai-vaporization"]) == 167
    for source_id, observations in by_source.items():
        for observation in observations:
            assert observation.point_conditions is not None
            temperature = observation.point_conditions["temperature_K"]
            composition = observation.point_conditions["composition"]
            assert temperature.locator is not None
            assert composition.locator is not None
            assert observation.identity.species.formula
            if source_id == "yakovlev-2024-cai-vaporization":
                assert observation.identity.species.phase.is_value
    for observation in crown_high_t_migrated.observations.values():
        if observation.value.kind is ValueKind.POINT:
            assert observation.point_conditions is not None
            assert all(
                condition.locator is not None
                for condition in observation.point_conditions.values()
            )

    extract_dir = _REPO_ROOT / "data" / "literature" / "extracts"
    yakovlev = yaml.safe_load(
        (extract_dir / "yakovlev-2024-cai-vaporization.yaml").read_text()
    )
    ca_reads = yakovlev["species"]["Ca"]["observations"][0]["values"]["points"][:3]
    cao = yakovlev["species"]["CaO"]["observations"][0]["values"]["points"][0]
    gehlenite = yakovlev["species"]["Ca2Al2SiO7"]["observations"][0]["values"]["points"][0]
    assert [point["T_K"] for point in ca_reads] == [2039.79, 2097.08, 2141.76]
    assert [point["p_atm"] for point in ca_reads] == [1.0e-7, 3.2e-7, 5.4e-7]
    for point, pixel in zip(
        ca_reads,
        ("pixel=(1048, 1237)", "pixel=(1157, 1047)", "pixel=(1242, 958)"),
        strict=True,
    ):
        assert point["locator"]["pdf_page_index"] == 2
        assert pixel in point["locator"]["note"]
    assert "pixel=(1062, 1242)" in ca_reads[0]["locator"]["note"]
    assert "pixel=(1152, 1049)" in ca_reads[1]["locator"]["note"]
    assert "pixel=(1238, 963)" in ca_reads[2]["locator"]["note"]
    assert "read_uncertainty_dex=0.0064183 dex" in ca_reads[0]["locator"]["note"]
    assert "read_uncertainty_dex=0.0025673 dex" in ca_reads[1]["locator"]["note"]
    assert "read_uncertainty_dex=0.0064183 dex" in ca_reads[2]["locator"]["note"]
    audit = (extract_dir / "yakovlev-2024-cai-vaporization.audit.md").read_text()
    assert "| Fig. 2A | Ca | 1 | [1048, 1237] | [1062, 1242] |" in audit
    assert "| Fig. 2A | Ca | 2 | [1157, 1047] | [1152, 1049] |" in audit
    assert "| Fig. 2A | Ca | 3 | [1242, 958] | [1238, 963] |" in audit
    assert cao["activity"] == 0.0098
    assert "pixel=(2476, 1499)" in cao["locator"]["note"]
    assert "pixel=(2464, 1501)" in cao["locator"]["note"]
    assert "| Fig. 2B | CaO | 1 | [2476, 1499] | [2464, 1501] |" in audit
    assert gehlenite["activity"] == 0.053
    assert "pixel=(356, 1467)" in gehlenite["locator"]["note"]
    assert "pixel=(352, 1471)" in gehlenite["locator"]["note"]
    assert "| Fig. 3A | Ca2Al2SiO7 | 1 | [356, 1467] | [352, 1471] |" in audit
    assert check_all_fidelity_samples_match(yakovlev) == []
    mutated = deepcopy(yakovlev)
    mutated["species"]["CaO"]["observations"][0]["values"]["points"][0]["activity"] = 0.0090
    assert check_all_fidelity_samples_match(mutated)
    profile = yakovlev["extraction"]["printed_text_values"][0]["values"]
    assert yakovlev["extraction"]["printed_text_values"][0]["locator"]["pdf_page_index"] == 2
    assert yakovlev["extraction"]["printed_text_values"][0]["locator"]["published_page"] == 31
    assert [profile[key] for key in (
        "core_akermanite_wt_pct",
        "mantle_akermanite_wt_pct",
        "rim_akermanite_wt_pct",
    )] == [50.0, 20.0, 7.0]
    sample = yakovlev["experiments"][0]["sample"]
    assert sample["printed_composition"]["state"]["reason"] == (
        "CAI type B named; only a qualitative mineral profile and quoted akermanite "
        "fractions printed; no initial oxide map"
    )
    sample_profile = sample["characterization"]["state"]["value"]
    assert "Kerekgyarto et al. (2016)" in sample_profile
    assert "approximately 50 wt. %" in sample_profile
    assert "drops to 20 wt. %" in sample_profile
    assert "up to 7 wt. % in the rim zone" in sample_profile

    kems = yaml.safe_load(
        (extract_dir / "kems-029-yakovlev-shornikov-2011.yaml").read_text()
    )
    kems_fe = kems["species"]["Fe"]["observations"][0]["values"]["points"][0]
    assert kems_fe["locator"]["pdf_page_index"] == 1
    reference_gap = next(
        gap
        for gap in yakovlev["extraction"]["schema_gaps"]
        if gap.get("quantity") == "pure-compound reference activities"
    )
    reference_reason = (
        "cited collectively; values and per-activity mapping not printed in this paper"
    )
    assert reference_gap["status"] == "typed_unavailable"
    assert reference_gap["reason"] == reference_reason
    reference_citation = (
        "(Shornikov et al., 1996; Bale et al., 2016; Shornikov, 2017)"
    )
    assert reference_citation in reference_gap["source_as_printed"]

    activity_lineage = {
        "yakovlev_2024_fig2b_cao_figure_only": (
            "CaO",
            "yakovlev_2024_fig2a_ca_figure_only",
        ),
        "yakovlev_2024_fig2b_mgo_figure_only": (
            "MgO",
            "yakovlev_2024_fig2a_mg_figure_only",
        ),
        "yakovlev_2024_fig2b_al2o3_figure_only": (
            "Al2O3",
            "yakovlev_2024_fig2a_al_figure_only",
        ),
        "yakovlev_2024_fig2b_sio2_figure_only": (
            "SiO2",
            "yakovlev_2024_fig2a_sio_figure_only",
        ),
    }
    migrated_observations = _source_observations(
        crown_high_t_migrated, "yakovlev-2024-cai-vaporization"
    )
    for activity_id, (oxide, pressure_id) in activity_lineage.items():
        values = next(
            series["values"]
            for series in yakovlev["species"][oxide]["observations"]
            if series["observation_id"] == activity_id
        )
        assert values["method_class"] == "measured_reduced"
        assert values["derived_from"] == [pressure_id]
        relation = values["derivation"]["relation"]
        assert "Eqs. (1)–(3)" in relation
        assert reference_citation in relation
        assert reference_reason in relation
        migrated = next(
            observation
            for observation in migrated_observations
            if activity_id in observation.observation_id
        )
        assert migrated.derived_from
        assert all(
            parent.startswith(
                f"yakovlev-2024-cai-vaporization::{pressure_id}::T="
            )
            for parent in migrated.derived_from
        )

    kems = yaml.safe_load(
        (extract_dir / "kems-029-yakovlev-shornikov-2011.yaml").read_text()
    )
    complementary = next(
        observation
        for observation in kems["species"]["Na"]["observations"]
        if observation["observation_id"]
        == "yakovlev_shornikov_2011_complementary_vapor_wt_pct"
    )["values"]
    pressure_series = {
        "kems_029_fig1_Na_psat_digitized",
        "kems_029_fig1_SiO_psat_digitized",
        "kems_029_fig2_SiO_psat_digitized",
        "kems_029_fig1_K_psat_digitized",
        "kems_029_fig1_Fe_psat_digitized",
        "kems_029_fig2_Fe_psat_digitized",
        "kems_029_fig1_Mg_psat_digitized",
        "kems_029_fig2_Mg_psat_digitized",
        "kems_029_fig1_Al_psat_digitized",
        "kems_029_fig2_Al_psat_digitized",
        "kems_029_fig1_Ca_psat_digitized",
        "kems_029_fig2_Ca_psat_digitized",
        "kems_029_fig1_TiO_psat_digitized",
        "kems_029_fig2_TiO_psat_digitized",
        "yakovlev_shornikov_2011_CAI_SiO_highT_about_1e-6_bar",
        "yakovlev_shornikov_2011_Po2_table_bar_calculated",
    }
    assert set(complementary["derived_from"]) == pressure_series
    derivation_relation = complementary["derivation"]["relation"]
    assert "Hertz–Knudsen equation" in derivation_relation
    assert "all 16 this-work partial-pressure source rows" in derivation_relation
