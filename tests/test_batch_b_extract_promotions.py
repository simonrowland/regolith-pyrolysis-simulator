from collections import Counter
from decimal import Decimal
from pathlib import Path

import yaml

from simulator.battery.migrate import fe3_fe2_ratio_from_oxide_wt_pct, wt_pct_to_mole_fraction
from simulator.battery.records import INITIAL_CHARGE_ONLY_PROXY_FLAG
from tests.battery.factories import migrate_one_extract
from tools.validate_literature_extracts import validate_extract_document


ROOT = Path(__file__).resolve().parents[1]
EXTRACTS = ROOT / "data/literature/extracts"


def _migrate(name: str):
    path = EXTRACTS / name
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert validate_extract_document(
        document, expected_source_id=path.stem, check_fidelity_match=True
    ) == []
    source_id = document["source_id"]
    migrator = migrate_one_extract(
        root=ROOT,
        path=path,
        index={source_id: dict(document["source"], source_id=source_id)},
        aliases={},
    )
    migrator.finalize()
    return migrator.result


def _point(result, observation_id: str) -> Decimal:
    observation = next(
        row
        for row in result.observations.values()
        if row.observation_id.endswith(f"::{observation_id}")
    )
    assert observation.value.point is not None
    return observation.value.point


def test_di_donato_granati_2000_migrates_printed_activity_cells() -> None:
    result = _migrate("di-donato-granati-2000.yaml")
    assert len(result.observations) == 95
    assert result.validation.hard_issues == ()
    assert _point(result, "di_donato_2000_t2_slag1_r1") == Decimal("0.015")
    assert _point(result, "di_donato_2000_t4_slag1_r2") == Decimal("0.078")
    assert all(
        observation.identity.reference_state.is_value
        for observation in result.observations.values()
    )
    for observation_id, formula in (
        ("di_donato_2000_t2_slag1_r1", "FeO"),
        ("di_donato_2000_t4_slag1_r1", "MnO"),
        ("di_donato_2000_t5_slag3_r6", "Cr2O3"),
    ):
        observation = next(
            row
            for row in result.observations.values()
            if row.observation_id.endswith(f"::{observation_id}")
        )
        standard_state = observation.identity.reference_state.value
        assert standard_state.convention.value == "raoultian_pure_endmember"
        assert standard_state.endmember.formula == formula
        assert standard_state.endmember.polymorph.is_unknown
    assert all(
        observation.identity.temperature_K.is_value
        and observation.point_conditions["temperature_K"].state.is_value
        and observation.point_conditions["temperature_K"].locator is not None
        for observation in result.observations.values()
    )


def test_shults_1994_migrates_printed_pressure_and_activity_cells() -> None:
    result = _migrate("shults-1994-mullite-evaporation.yaml")
    assert len(result.observations) == 45
    assert _point(result, "shults_1994_t6_al2o3_activity_1833k") == Decimal("1.05")
    assert _point(result, "shults_1994_t6_sio2_activity_2033k") == Decimal("0.17")
    assert all(
        observation.identity.temperature_K.is_value
        and observation.point_conditions["temperature_K"].state.is_value
        and observation.point_conditions["temperature_K"].locator is not None
        for observation in result.observations.values()
    )


def test_ostrovski_2000_migrates_printed_activity_cells() -> None:
    result = _migrate("ostrovski-2000-cao-tio2-sio2.yaml")
    assert len(result.observations) == 40
    assert result.validation.hard_issues == ()
    assert _point(result, "ostrovski_2000_table4_s7_activity") == Decimal("0.84")
    assert _point(result, "ostrovski_2000_table4_s7_activity_coefficient") == Decimal(
        "1.615"
    )
    located = [
        observation
        for observation in result.observations.values()
        if observation.point_conditions
    ]
    assert len(located) == 38
    assert all(
        observation.point_conditions["temperature_K"].state.is_value
        and observation.point_conditions["temperature_K"].locator is not None
        for observation in located
    )

    source_path = EXTRACTS / "ostrovski-2000-cao-tio2-sio2.yaml"
    document = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    context_rows = {
        row["observation_id"]: row
        for species in document["species"].values()
        for row in species.get("context") or []
    }
    sc456_context_ids = {
        *(f"ostrovski_2000_qualifying_statement_{index:02}" for index in range(1, 11)),
        "ostrovski_2000_qualifying_statement_22",
        "ostrovski_2000_verbatim_statement_04",
        "ostrovski_2000_verbatim_statement_05",
        "ostrovski_2000_verbatim_statement_07",
        "ostrovski_2000_verbatim_statement_09",
        "ostrovski_2000_verbatim_statement_10",
        "ostrovski_2000_verbatim_statement_11",
    }
    assert sc456_context_ids <= context_rows.keys()
    assert all(
        context_rows[observation_id]["values"]["method_class"]
        == "quoted_attributed"
        for observation_id in sc456_context_ids
    )


# Printed Table 4 H2O EMPA cells. Each sample is stored on the FeO and Fe2O3
# rows, so the count is 2. These are the analytical-total water weights, not
# the separate H2O_wt_pct column.
_GAILLARD_TABLE4_H2O_EMPA = (
    ("2/1", "5.21", 2),
    ("2/3", "5.56", 2),
    ("2/5", "4.96", 2),
    ("2/7", "5.03", 2),
    ("2/8", "5.00", 2),
    ("3/1", "3.25", 2),
    ("3/10", "7.1", 2),
    ("3/11", "2.66", 2),
    ("3/12", "6.44", 2),
    ("3/13", "6.77", 2),
    ("3/2", "6.71", 2),
    ("3/3", "6.55", 2),
    ("3/4", "5.85", 2),
    ("3/5", "3.56", 2),
    ("3/6", "6.59", 2),
    ("3/7", "6.88", 2),
    ("3/8", "6.02", 2),
    ("3/9", "4.99", 2),
    ("4/1", "6.25", 2),
    ("4/2", "5.95", 2),
    ("4/3", "6.35", 2),
    ("4/4", "6.09", 2),
    ("4/5", "6.01", 2),
    ("4/6", "5.01", 2),
    ("4/7", "4.36", 2),
    ("4/8", "4.22", 2),
    ("5/1", "5.10", 2),
    ("5/2", "4.50", 2),
    ("6/1", "6.68", 2),
    ("6/11", "6.45", 2),
    ("6/12", "6.81", 2),
    ("6/2", "6.97", 2),
    ("6/3", "6.58", 2),
    ("6/4", "6.97", 2),
    ("6/5", "7.15", 2),
    ("6/6", "6.80", 2),
)

# Table 5's measured glass analysis for sample 7/1 (PDF p. 19).
_GAILLARD_RUN7_MEASURED_PHASE_OXIDES = {
    "SiO2": Decimal("70.22"),
    "Al2O3": Decimal("14.93"),
    "FeO": Decimal("3.77"),
    "CaO": Decimal("2.50"),
    "Na2O": Decimal("3.43"),
    "K2O": Decimal("3.18"),
}

# Table 2's starting glass Ca3 for sample 7/1 (PDF p. 11).
_GAILLARD_RUN7_STARTING_CHARGE = {
    "SiO2": Decimal("76.33"),
    "Al2O3": Decimal("11.92"),
    "FeOT": Decimal("1.97"),
    "CaO": Decimal("2.51"),
    "Na2O": Decimal("2.40"),
    "K2O": Decimal("2.81"),
}


def _table4_row(table4_rows, parent_id: str, sample: str):
    matches = [
        observation
        for observation in table4_rows
        if f"{parent_id}::" in observation.observation_id
        and f":row={sample}:" in observation.observation_id
    ]
    assert len(matches) == 1
    return matches[0]


def _printed_h2o_empa(item: dict) -> str | None:
    sibling = item.get("H2O_EMPA")
    if isinstance(sibling, str) and sibling.strip() not in {"", "–", "-"}:
        return sibling
    nested = (item.get("point_conditions") or {}).get("H2O_EMPA")
    if isinstance(nested, dict):
        value = (nested.get("state") or {}).get("value")
        if isinstance(value, str) and value.strip() not in {"", "–", "-"}:
            return value
    return None


def test_gaillard_2003_migrates_printed_activity_cells() -> None:
    result = _migrate("gaillard-2003-hydrous-silicic-melt-activity.yaml")
    assert len(result.observations) == 312
    ratios = [
        row for row in result.observations.values()
        if row.identity.quantity.value == "fe3_fe2_ratio"
    ]
    assert len(ratios) == 52
    assert all(
        row.value.point is not None and row.derived_from and row.derivation
        and row.identity.temperature_K.is_value and row.point_conditions
        for row in ratios
    )
    # Table 5, PDF pp. 19–20. Only the two slash cells use the mole column.
    first = next(row for row in ratios if ":row=1/1:" in row.observation_id)
    assert first.value.point == fe3_fe2_ratio_from_oxide_wt_pct(Decimal("0.91"), Decimal("9.55"))
    assert first.identity.temperature_K.value == Decimal("1483.15")
    assert sum("delta_NNO" in row.point_conditions for row in ratios) == 42
    for sample, printed in (("6/11", "0.45"), ("6/12", "0.27")):
        row = next(row for row in ratios if f":row={sample}:" in row.observation_id)
        assert row.value.point == 2 * Decimal(printed)
        (name, parameter), = row.derivation.parameters
        assert name == "original_X_Fe2O3_over_X_FeO"
        assert parameter.state.value == Decimal(printed)
        assert parameter.locator is not None
        assert row.identity.temperature_K.value == Decimal("1273.15")
    assert result.validation.hard_issues == ()
    table4_rows = [
        observation
        for observation in result.observations.values()
        if "gaillard_2003_table4_run" in observation.observation_id
    ]
    assert len(table4_rows) == 96
    run7_fe2o3 = _table4_row(
        table4_rows, "gaillard_2003_table4_run7_a_fe2o3", "7/1"
    )
    run7_fe2o3_second = _table4_row(
        table4_rows, "gaillard_2003_table4_run7_a_fe2o3", "7/2"
    )
    run7_feo = _table4_row(table4_rows, "gaillard_2003_table4_run7_a_feo", "7/1")
    document = yaml.safe_load(
        (EXTRACTS / "gaillard-2003-hydrous-silicic-melt-activity.yaml").read_text(
            encoding="utf-8"
        )
    )
    source_rows = [
        (observation["observation_id"], item)
        for species in document["species"].values()
        for observation in species["observations"]
        if "table4" in observation.get("observation_id", "")
        for item in observation["values"]["series"]
    ]
    assert len(source_rows) == 96
    assert run7_fe2o3.value.point == Decimal("0.099")
    assert run7_fe2o3_second.value.point == Decimal("0.102")
    assert run7_feo.value.point == Decimal("0.017")
    assert run7_fe2o3.identity.composition.is_value
    assert run7_fe2o3.identity.reference_state.is_value
    # Table 5's measured glass analysis (PDF p. 19) lives in
    # measured_phase_composition_mass_percent; the Table 2 Ca3 charge (PDF p. 11)
    # supplies the input composition.
    run7_source_point = next(
        item
        for parent_id, item in source_rows
        if parent_id == "gaillard_2003_table4_run7_a_fe2o3"
        and item["sample"] == "7/1"
    )
    measured_phase = {
        component: Decimal(value)
        for component, value in run7_source_point[
            "measured_phase_composition_mass_percent"
        ].items()
    }
    assert measured_phase == _GAILLARD_RUN7_MEASURED_PHASE_OXIDES
    starting_charge = {
        component: Decimal(value)
        for component, value in run7_source_point["point_conditions"][
            "composition"
        ]["state"]["value"]["components"].items()
    }
    assert starting_charge == _GAILLARD_RUN7_STARTING_CHARGE
    assert "H2O_EMPA" not in run7_fe2o3.point_conditions
    dry_oxides = wt_pct_to_mole_fraction(_GAILLARD_RUN7_STARTING_CHARGE)
    assert dict(run7_fe2o3.identity.composition.value.components) == dict(
        dry_oxides.components
    )
    assert dict(run7_feo.identity.composition.value.components) == dict(
        dry_oxides.components
    )
    assert (
        run7_fe2o3.point_conditions["delta_NNO"].state.value == Decimal("7.3")
    )
    assert run7_fe2o3.point_conditions["delta_NNO"].locator is not None
    run2_feo = _table4_row(table4_rows, "gaillard_2003_table4_run2_a_feo", "2/1")
    run3_feo = _table4_row(table4_rows, "gaillard_2003_table4_run3_a_feo", "3/1")
    for observation in (run2_feo, run3_feo):
        composition = observation.identity.composition
        assert composition is not None and composition.is_value
        assert composition.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
    assert run2_feo.point_conditions["H2O_EMPA"].state.value == Decimal("5.21")
    assert run2_feo.point_conditions["H2O_EMPA"].locator is not None
    assert run2_feo.point_conditions["printed_composition"].state.value[
        "FeO"
    ] == Decimal("8.84")
    assert run2_feo.point_conditions["printed_composition"].locator is not None
    # Sample 3/1 prints H2O_wt_pct 3.03 and analytical H2O EMPA 3.25.
    assert run3_feo.point_conditions["H2O_EMPA"].state.value == Decimal("3.25")
    located_water = Counter()
    for observation in table4_rows:
        located = observation.point_conditions.get("H2O_EMPA")
        if located is None:
            continue
        sample = observation.observation_id.split(":row=", 1)[1].split(":", 1)[0]
        located_water[(sample, located.state.value)] += 1
    assert located_water == Counter(
        {
            (sample, Decimal(weight)): count
            for sample, weight, count in _GAILLARD_TABLE4_H2O_EMPA
        }
    )
    hydrous_source = 0
    for parent_id, item in source_rows:
        migrated = _table4_row(table4_rows, parent_id, str(item["sample"]))
        printed_water = _printed_h2o_empa(item)
        if printed_water is None:
            assert migrated.identity.composition.is_value
            assert "H2O_EMPA" not in migrated.point_conditions
            continue
        hydrous_source += 1
        composition = migrated.identity.composition
        assert composition is not None and composition.is_value
        assert composition.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
        assert migrated.point_conditions["H2O_EMPA"].state.value == Decimal(
            printed_water
        )
        assert migrated.point_conditions["printed_composition"].locator is not None
    assert hydrous_source == 72
    assert all(
        observation.identity.temperature_K.is_value
        and observation.point_conditions["temperature_K"].state.is_value
        and observation.point_conditions["temperature_K"].locator is not None
        and observation.point_conditions["delta_NNO"].state.is_value
        and observation.point_conditions["delta_NNO"].locator is not None
        for observation in table4_rows
    )


def test_shimaoka_nakamura_1991_migrates_table1_cells() -> None:
    result = _migrate("shimaoka-nakamura-1991-iau-colloq126-79.yaml")
    assert len(result.observations) == 30
    assert _point(result, "shimaoka_1991_na_run_89a_concentration") == Decimal(
        "2074"
    )
    document = yaml.safe_load(
        (EXTRACTS / "shimaoka-nakamura-1991-iau-colloq126-79.yaml").read_text(
            encoding="utf-8"
        )
    )
    rates = [
        observation
        for species in document["species"].values()
        for observation in species["observations"]
        if observation.get("type") == "rate_series"
        and observation.get("locator", {}).get("table") == "1"
        and observation.get("units") == "cm3 min-1 cm-2 as printed"
    ]
    assert len(rates) == 15
    for source_rate in rates:
        observation = next(
            row
            for row in result.observations.values()
            if row.observation_id.endswith(f"::{source_rate['observation_id']}")
        )
        assert source_rate["values"]["quantity"] == "per_area_volumetric_rate"
        assert source_rate["values"]["status"] == "typed_refusal"
        assert source_rate["units"] == "cm3 min-1 cm-2 as printed"
        assert source_rate["locator"]["row"]
        assert source_rate["locator"]["column"].startswith("k ")
        assert "k_cm3_min_cm2_as_printed" in source_rate["values"]
        assert observation.identity.quantity.is_unknown
        assert observation.value.kind.value == "unavailable"
        assert observation.admission.status.value == "rejected"
    assert all(
        observation.identity.temperature_K.is_value
        and observation.point_conditions["temperature_K"].state.is_value
        and observation.point_conditions["temperature_K"].locator is not None
        for observation in result.observations.values()
    )


def test_shornikov_2013_migrates_printed_gibbs_energies() -> None:
    result = _migrate("shornikov-2013-potassium-silicate-thermodynamics.yaml")
    assert len(result.observations) == 27
    assert _point(result, "shornikov_2013_t3_solid_k2sio3") == Decimal("-1089.318")
    assert _point(result, "shornikov_2013_t3_liquid_k2sio3") == Decimal("-1099.514")
    located = [
        observation
        for observation in result.observations.values()
        if observation.point_conditions
    ]
    assert len(located) == 26
    assert all(
        observation.identity.temperature_K.is_value
        and observation.point_conditions["temperature_K"].state.is_value
        and observation.point_conditions["temperature_K"].locator is not None
        for observation in located
    )


def test_adamkovicova_1980_ingested_count_and_pdf_cells() -> None:
    result = _migrate("adamkovicova-1980-casio3-heat-of-fusion.yaml")
    # 42 = 25 parents-and-scored-points, minus the 3 parents of the Hrel and
    # melt-cooling series, plus their 16 printed children, plus the 5 Table
    # III solution-mean children in place of that parent. 25 dropped the
    # printed Hrel and melt-cooling cells. 47 also exploded Table II, whose
    # enthalpy is only in delta_Hsol_kJ_mol-1_as_printed and whose other
    # number is the measurement index, so Table II stays one parent.
    # Printed children, Silikáty XXIV (1980):
    # Table I p. 195 Hrel,CS,c kJ/mol: 1506 K 448.8, 1576 K 459.8,
    # 1630 K 466.3, 1678 K 474.2, 1730 K 483.1, 1780 K 492.5.
    # Table III p. 196 Hrel,CS,m kJ/mol: 1829 K 557.6, 1848 K 559.4,
    # 1859 K 561.2, 1915 K 567.8, 1961 K 577.9.
    # Table III p. 196 −ΔHcool,CS,m kJ/mol: 1829 K 217.1, 1848 K 219.9,
    # 1859 K 222.2, 1915 K 230.5, 1961 K 238.9.
    # Table III p. 196 −ΔHsol kJ/mol: 1829 K 340.5, 1848 K 339.5,
    # 1859 K 339.0, 1915 K 337.3, 1961 K 339.0.
    assert len(result.observations) == 42
    assert result.validation.hard_issues == ()
    assert _point(result, "adamkovicova_1980_heat_of_fusion_at_1817K") == Decimal(
        "57.3"
    )
    fusion = next(
        row
        for row in result.observations.values()
        if row.observation_id.endswith(
            "::adamkovicova_1980_heat_of_fusion_at_1817K"
        )
    )
    assert fusion.identity.species.phase.is_value
    assert fusion.identity.species.phase.value.value == "cr"
    assert fusion.identity.species.polymorph.is_value
    assert fusion.identity.species.polymorph.value.value == "cyclowollastonite"
    assert any(
        "adamkovicova_1980_table1_solid_cooling_measured" in row.observation_id
        and row.value.point == Decimal("139.6")
        for row in result.observations.values()
    )


def test_shornikov_2000_migrates_printed_transition_temperatures() -> None:
    result = _migrate("shornikov-2000-aluminosilicate-vaporization.yaml")
    assert len(result.observations) == 46
    assert _point(result, "shornikov_2000_table1_row_01") == Decimal("1986")
    assert _point(result, "shornikov_2000_table1_row_02") == Decimal("1996")
    assert all(
        observation.point_conditions["temperature_K"].state.is_value
        and observation.point_conditions["temperature_K"].locator is not None
        for observation in result.observations.values()
    )


def test_shilov_1998_migrates_printed_po_pressures() -> None:
    result = _migrate("shilov-1998-sno-zno-p2o5-vaporization.yaml")
    # The 92 already include Table 4's 20 atomic oxygen points and Table 5's
    # 9 activity cells; 112 was the count with blank-cell suppression off.
    # Each head value equals the parent column it was split from.
    assert len(result.observations) == 92
    assert result.validation.hard_issues == ()
    migrated_po_rows = [
        observation
        for observation in result.observations.values()
        if "table2_PO_partial_pressures::points:" in observation.observation_id
        and observation.value.point is not None
    ]
    document = yaml.safe_load(
        (EXTRACTS / "shilov-1998-sno-zno-p2o5-vaporization.yaml").read_text(
            encoding="utf-8"
        )
    )
    source_po = next(
        observation
        for observation in document["species"]["PO"]["observations"]
        if observation["observation_id"] == "shilov_1998_table2_PO_partial_pressures"
    )
    source_points = source_po["values"]["points"]
    assert len(migrated_po_rows) == len(source_points)
    zinc_phosphate_attribution = (
        "Shornikov, Shilov, and Shultz (1996), A Mass Spectrometric Investigation "
        "on the Thermodynamic Properties of Melts in the ZnO–P2O5 System, reference [4]."
    )
    tin_pyrophosphate_attribution = (
        "Lopatin and Semenov (1996), A Mass Spectrometric Investigation on the "
        "Vaporization of Sn2P2O7, reference [7]."
    )
    assert source_points[0]["method_class"] == "quoted_attributed"
    assert source_points[0]["attribution"] == zinc_phosphate_attribution
    context_rows = {
        row["observation_id"]: row
        for species in document["species"].values()
        for row in species.get("context") or []
    }
    spectrum_context = context_rows[
        "shilov_1998_table1_spectrum_conditions_and_normalization"
    ]["values"]["spectra"]
    assert spectrum_context[0]["method_class"] == "quoted_attributed"
    assert spectrum_context[2]["method_class"] == "quoted_attributed"
    for observation_id, point_index, attribution in (
        ("shilov_1998_table2_P2_partial_pressures", 0, zinc_phosphate_attribution),
        ("shilov_1998_table2_PO2_partial_pressures", 0, zinc_phosphate_attribution),
        ("shilov_1998_table2_PO2_partial_pressures", 5, tin_pyrophosphate_attribution),
        ("shilov_1998_table2_Zn_partial_pressures", 0, zinc_phosphate_attribution),
        ("shilov_1998_table2_SnO_partial_pressures", 4, tin_pyrophosphate_attribution),
        ("shilov_1998_table2_SnPO3_partial_pressures", 4, tin_pyrophosphate_attribution),
        ("shilov_1998_table5_P2O5_activities", 0, zinc_phosphate_attribution),
        ("shilov_1998_table5_SnO_activities", 4, tin_pyrophosphate_attribution),
        ("shilov_1998_table5_ZnO_activities", 0, zinc_phosphate_attribution),
    ):
        source_observation = next(
            row
            for species in document["species"].values()
            for row in species.get("observations") or []
            if row["observation_id"] == observation_id
        )
        point = source_observation["values"]["points"][point_index]
        assert point["method_class"] == "quoted_attributed"
        assert point["attribution"] == attribution
    po_by_x_sno = {
        Decimal(str(source_point["xSnO_mol_pct"])): migrated.value.point
        for source_point, migrated in zip(source_points, migrated_po_rows)
    }
    # Table 2, p. 402 prints 1.51e-7 and 1.77e-7 atm at xSnO=40.0/46.7 mol%;
    # the migrated pressure values are in Pa.
    assert po_by_x_sno[Decimal("40.0")] == Decimal("0.015300075")
    assert po_by_x_sno[Decimal("46.7")] == Decimal("0.017934525")


def test_di_donato_derived_slag_compositions() -> None:
    name = "di-donato-granati-2000.yaml"
    document = yaml.safe_load((EXTRACTS / name).read_text())
    migrated = {
        row.observation_id.split("::")[-1]: row
        for row in _migrate(name).observations.values()
    }
    # Table 1, p. 14, columns 1–8 in CaO, SiO2, Al2O3 order.
    masters = {
        1: (62, 3, 35), 2: (62, 5, 33), 3: (59, 1, 40), 4: (62, 9, 29),
        5: (58, 5, 37), 6: (59, 7, 34), 7: (60, 9, 31), 8: (60, 15, 25),
    }
    amounts = {}
    for oxide, group in document["species"].items():
        for row in group["observations"]:
            key = row["observation_id"]
            values = row["values"]
            slag = values["base_slag_id"]
            c = Decimal(str(values[f"{oxide}_mass_percent"]))
            condition = row["point_conditions"]["composition"]
            loc = condition["locator"]
            assert all(loc[k] == v for k, v in row["locator"].items())
            assert f"DERIVED from p. 14 Table 1 slag {slag} " in loc["note"]
            body = condition["state"]["value"]
            assert body["basis"] == "derived_composition"
            assert body["amount_basis"] == "mass_percent"
            wt = {k: Decimal(str(v)) for k, v in body["components"].items()}
            assert sum(wt.values()) == 100
            assert wt[oxide] == c
            for component, percent in zip(("CaO", "SiO2", "Al2O3"), masters[slag]):
                assert wt[component] * 100 == percent * (100 - c)
            amounts[key] = wt

            obs = migrated[key]
            located = obs.point_conditions["composition"]
            assert located.locator.note == loc["note"]
            assert located.inference is not None
            assert obs.identity.temperature_K.value == Decimal("1873.15")
            composition = obs.identity.composition.value
            assert composition.basis == located.state.value.basis == "derived_composition"
            assert dict(composition.components) == dict(wt_pct_to_mole_fraction(wt).components)

    assert amounts.keys() == migrated.keys()
    # Hand balances per 100 g from Table 2 row 1, Table 4 row 4 and Table 5 row 15.
    assert amounts["di_donato_2000_t2_slag1_r1"] == {
        "CaO": Decimal("61.3552"), "SiO2": Decimal("2.9688"),
        "Al2O3": Decimal("34.636"), "FeO": Decimal("1.04"),
    }
    assert amounts["di_donato_2000_t4_slag1_r4"] == {
        "CaO": Decimal("54.25"), "SiO2": Decimal("2.625"),
        "Al2O3": Decimal("30.625"), "MnO": Decimal("12.5"),
    }
    assert amounts["di_donato_2000_t5_slag3_r6"] == {
        "CaO": Decimal("46.61"), "SiO2": Decimal("0.79"),
        "Al2O3": Decimal("31.6"), "Cr2O3": Decimal("21.00"),
    }


def test_di_donato_pure_phases_and_chromium_input_caveat() -> None:
    rows = _migrate("di-donato-granati-2000.yaml").observations.values()
    chromium = 0
    saturation = set()
    for row in rows:
        oxide = row.identity.reference_state.value.endmember
        assert oxide.phase.value.value == {"FeO": "l", "MnO": "cr", "Cr2O3": "cr"}[oxide.formula]
        references = [
            n.reason for n in row.notices
            if "reference phase" in n.reason.lower() or "Reference state inference" in n.reason
        ]
        assert len(references) == 1
        melting_point = {"FeO": 1650, "MnO": 2115, "Cr2O3": 2603}[oxide.formula]
        assert f"{oxide.formula} melting point of {melting_point} K" in references[0]
        assert "inferred=true" in references[0] and "not printed" in references[0]
        if any("consistent with saturation" in n.reason for n in row.notices):
            assert row.value.point == 1
            saturation.add(row.observation_id.split("::")[-1])
        if oxide.formula == "Cr2O3":
            chromium += 1
            assert any(
                notice.reason.startswith("stated_default_activity_model:")
                and "total chromium" in notice.reason
                and "Cr(II) is possible and would not be seen" in notice.reason
                for notice in row.notices
            )
    assert chromium == 43
    assert saturation == {"di_donato_2000_t5_slag3_r7", "di_donato_2000_t5_slag6_r7"}
