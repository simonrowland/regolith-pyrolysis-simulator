from __future__ import annotations

import time
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import simulator.battery.migrate as migrate_module
import simulator.battery.score as score_module
from simulator.battery.enums import (
    AdmissionStatus,
    Authority,
    Engine,
    EvidenceClass,
    ExecutionState,
    Fo2Mode,
    MethodToken,
    NoticeKind,
    Phase,
    QUANTITY_UNITS,
    Quantity,
    ReferenceStateConvention,
    Rail,
    RefusalReason,
    ResidualStatus,
    ValueKind,
)
from simulator.battery.identity import quantity_token
from simulator.battery.records import Execution, State
from simulator.battery.score import (
    EnginePrediction,
    ScoreContext,
    compile_residual,
    load_score_context,
    score_store,
)
from simulator.melt_backend.alphamelts import (
    ALPHAMELTS_REASON_K2O_SIO2_MELT_ABORTS,
)
from tests.battery.test_migrate import (
    _migrate_real_extract,
    assert_extract_source_mutation_fails,
)
from tools.validate_literature_extracts import check_all_fidelity_samples_match

ROOT = Path(__file__).resolve().parents[2]
SID = "eliezer-howald-1978-potassium-silicate-vapor-pressure"
EXTRACT = ROOT / "data/literature/extracts" / f"{SID}.yaml"


def _doc():
    return yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))


def _source_observations(doc):
    return {
        observation["observation_id"]: observation
        for group in doc["species"].values()
        for observation in group.get("observations", [])
    }


def _source_context(doc):
    return {
        observation["observation_id"]: observation
        for group in doc["species"].values()
        for observation in group.get("context", [])
    }


def _migrated():
    doc = _doc()
    with patch.object(migrate_module, "discover_extracts", return_value=[EXTRACT]):
        migrator = migrate_module.Migrator(root=ROOT)
        migrator.migrate_extracts()
        migrator.finalize()
    rows = {
        row.observation_id.rsplit("::", 1)[1]: row
        for row in migrator.result.observations.values()
        if row.source_id == SID
    }
    return doc, rows, migrator


def _scored_figure1_points(context):
    return tuple(
        sorted(
            (
                row
                for row in context.observations.values()
                if row.source_id == SID
                and isinstance(row.provenance, dict)
                and row.provenance.get("score_preset")
                == "eliezer_howald_1978_figure1"
                and quantity_token(row.identity) is Quantity.P_PARTIAL
            ),
            key=lambda row: row.observation_id,
        )
    )


@pytest.fixture(scope="module")
def _eliezer_figure1_score_context(tmp_path_factory):
    started = time.process_time()
    workdir = tmp_path_factory.mktemp("eliezer-figure1-score")
    migrated = _migrate_real_extract(workdir, f"{SID}.yaml", write=False)
    root = workdir / "tree"
    preset_experiments, preset_observations = (
        score_module._eliezer_howald_figure1_scoring_preset(
            root,
            works=migrated.works,
            experiments=migrated.experiments,
            tokens=(SID,),
        )
    )
    context = ScoreContext(
        works=migrated.works,
        experiments={**migrated.experiments, **preset_experiments},
        observations={**migrated.observations, **preset_observations},
        root=root,
    )
    return context, time.process_time() - started


def _figure1_numeric_prediction(row, predicted_pa):
    ladder_notice = score_module.Notice(
        kind=NoticeKind.OUT_OF_CERTIFIED_BAND,
        affected_quantities=(Quantity.P_PARTIAL,),
        reason="fo2_tier=4; route=intrinsic_melt_fO2; borrowed",
        origin="fo2_ladder",
        authority=Authority.BRIDGE,
        fo2_mode=Fo2Mode.SHARED_LADDER,
    )
    return EnginePrediction(
        engine=Engine.INTERNAL_ANALYTICAL,
        channel="internal-analytical",
        execution=Execution(
            state=ExecutionState.PRODUCED,
            call_evidence="figure1 numeric-path pin",
        ),
        value=predicted_pa,
        unit="Pa",
        authority=Authority.BRIDGE,
        notices=(ladder_notice,),
        coefficient_sources=score_module.ENGINE_COEFFICIENT_SOURCES[
            Engine.INTERNAL_ANALYTICAL
        ],
        lineage_complete=True,
        identity=replace(
            row.identity,
            fO2_Pa=State.of(Decimal("1e-4")),
        ),
    )


def test_eliezer_howald_source_cells_and_render_pins():
    doc = _doc()
    assert doc["source_id"] == SID
    assert check_all_fidelity_samples_match(doc) == []

    source = _source_observations(doc)
    contexts = _source_context(doc)
    assert len(source) == 17
    numeric_pins = {
        "eliezer_howald_1978_table1_x021537_hm827": "-82.7",
        "eliezer_howald_1978_table1_x033497_hm594": "-59.4",
        "eliezer_howald_1978_table1_x028548_hm632": "-63.2",
        "eliezer_howald_1978_table1_x034025_hm630": "-63.0",
        "eliezer_howald_1978_phase_diagram_x0102_loggamma2": "0.0212",
        "eliezer_howald_1978_phase_diagram_x0297_loggamma2": "0.0459",
        "eliezer_howald_1978_phase_diagram_x0102_sio2_activity": "0.94293",
        "eliezer_howald_1978_phase_diagram_x0297_sio2_activity": "0.78139",
        "eliezer_howald_1978_gibbs_duhem_x0293_loggamma2": "-0.012",
        "eliezer_howald_1978_tridymite_ko05_activity_1743": "0.7157e-6",
        "eliezer_howald_1978_table1_x0390_excess_enthalpy_at_1500k": "-15.0",
    }
    for observation_id, expected in numeric_pins.items():
        values = source[observation_id]["values"]
        actual = values.get("value", values.get("gamma", values.get("activity")))
        assert str(actual) == expected, observation_id

    assert source["eliezer_howald_1978_table1_x021537_hm827"]["locator"]["table"] == "I"
    assert source["eliezer_howald_1978_table1_x021537_hm827"]["locator"]["page"] == 3
    assert source["eliezer_howald_1978_tridymite_ko05_activity_1743"]["locator"]["page"] == 5
    assert contexts["eliezer_howald_1978_figure3_context"]["values"]["marker_legend_as_printed"].startswith(
        "Diamonds: nonequilibrium glass"
    )
    figure_context = contexts["eliezer_howald_1978_figure1_context"]["values"]
    assert figure_context["point_read_count"] == 11
    expected_figure_reads = {
        "01": ("5.33", "-3.98", (258, 151)),
        "02": ("5.41", "-4.50", (284, 283)),
        "03": ("5.60", "-4.75", (344, 350)),
        "06": ("5.64", "-5.11", (354, 441)),
        "07": ("5.99", "-5.56", (466, 554)),
        "08": ("6.38", "-6.04", (587, 686)),
        "09": ("6.31", "-6.27", (565, 744)),
        "10": ("6.46", "-6.47", (613, 795)),
        "11": ("6.62", "-6.56", (663, 819)),
        "12": ("6.91", "-7.25", (752, 991)),
        "13": ("7.25", "-8.24", (860, 1253)),
    }
    figure_prefix = "eliezer_howald_1978_figure1_point"
    actual_figure_reads = {
        observation_id[len(figure_prefix) : -len("_context")]: (
            context["values"]["ten4_over_T_as_printed"],
            context["values"]["log_p_as_printed"],
            (
                context["values"]["pixel_center_600dpi_crop"]["x"],
                context["values"]["pixel_center_600dpi_crop"]["y"],
            ),
        )
        for observation_id, context in contexts.items()
        if observation_id.startswith(figure_prefix)
    }
    assert actual_figure_reads == expected_figure_reads
    table3 = contexts["eliezer_howald_1978_table3_standard_state_context"]["values"]
    assert table3["printed_row_count"] == 8
    assert len(table3["rows_as_printed"]) == 8
    assert sum(
        value is not None
        for row in table3["rows_as_printed"]
        for key, value in row.items()
        if key != "material"
    ) == 47
    assert table3["rows_as_printed"][-1] == {
        "material": "K2Si2O5(s)",
        "H°298.15_cal_mol-1": "-609691.4",
        "H°1000_cal_mol-1": "-557657.4",
        "Phi°1000_cal_mol-1_K-1": "67.1074",
        "Cp_a": "51.638",
        "Cp_10^3b": "5.504",
        "Cp_10^6c": "-1.55864",
        "Cp_10^9d": None,
    }
    labels = contexts["eliezer_howald_1978_table2_enthalpy_coefficients_context"]["values"]["row_labels_as_printed"]
    assert labels[5] == "Corrected to 1500 K^{6,11}"


def test_every_migrated_numeric_value_and_conditions():
    doc, rows, migrator = _migrated()
    source = _source_observations(doc)
    assert len(rows) == 17
    assert migrator.result.validation is not None
    assert migrator.result.validation.hard_issues == ()

    expected = {
        "eliezer_howald_1978_tridymite_ko05_activity_1743": (
            "activity", "cr", Decimal("7.157E-7"), "1743", "0.0234"
        ),
        "eliezer_howald_1978_phase_diagram_x0102_loggamma2": (
            "activity_coefficient", "l", Decimal("1.050025872110884390048590125"), "1784", "0.102"
        ),
        "eliezer_howald_1978_phase_diagram_x0297_loggamma2": (
            "activity_coefficient", "l", Decimal("1.111475771060506411027077244"), "1150", "0.297"
        ),
        "eliezer_howald_1978_phase_diagram_x0102_sio2_activity": (
            "activity", "l", Decimal("0.94293"), "1784", "0.102"
        ),
        "eliezer_howald_1978_phase_diagram_x0297_sio2_activity": (
            "activity", "l", Decimal("0.78139"), "1150", "0.297"
        ),
        "eliezer_howald_1978_gibbs_duhem_x0293_loggamma2": (
            "activity_coefficient", "l", Decimal("0.9727472237769651030569188396"), "1784", "0.293"
        ),
    }
    for observation_id, (quantity, phase, value, temperature, x_ko05) in expected.items():
        row = rows[observation_id]
        assert row.value.kind is ValueKind.POINT, observation_id
        assert row.value.point == value, observation_id
        assert row.identity.quantity.value.value == quantity, observation_id
        assert row.identity.species.phase.value.value == phase, observation_id
        temperature_condition = row.point_conditions["temperature_K"]
        assert temperature_condition.state.is_value, observation_id
        assert temperature_condition.state.value == Decimal(temperature), observation_id
        assert row.identity.temperature_K.is_value, observation_id
        assert row.identity.temperature_K.value == Decimal(temperature), observation_id
        assert row.identity.composition.is_value, observation_id
        composition = dict(row.identity.composition.value.components)
        assert composition["KO0.5"] == Decimal(x_ko05), observation_id
        assert row.identity.total_pressure_Pa is None or not row.identity.total_pressure_Pa.is_value
        assert row.identity.fO2_Pa is None or not row.identity.fO2_Pa.is_value

    expected_enthalpies = {
        "eliezer_howald_1978_hbar2_x0297": (
            Decimal("3.59824"),
            "SiO2",
            Decimal("0.297"),
            Decimal("0.703"),
            None,
        ),
        "eliezer_howald_1978_table1_x021537_hm827": (
            Decimal("-346.0168"),
            "KO0.5",
            Decimal("0.21537"),
            Decimal("0.78463"),
            "argon",
        ),
        "eliezer_howald_1978_table1_x028548_hm632": (
            Decimal("-264.4288"),
            "KO0.5",
            Decimal("0.28548"),
            Decimal("0.71452"),
            "argon",
        ),
        "eliezer_howald_1978_table1_x033497_hm594": (
            Decimal("-248.5296"),
            "KO0.5",
            Decimal("0.33497"),
            Decimal("0.66503"),
            "argon",
        ),
        "eliezer_howald_1978_table1_x034025_hm630": (
            Decimal("-263.592"),
            "KO0.5",
            Decimal("0.34025"),
            Decimal("0.65975"),
            "argon",
        ),
    }
    for observation_id, (
        value,
        species,
        x_ko05,
        x_sio2,
        atmosphere,
    ) in expected_enthalpies.items():
        row = rows[observation_id]
        assert row.value.kind is ValueKind.POINT, observation_id
        assert row.value.point == value, observation_id
        quantity = row.identity.quantity.value
        assert quantity is Quantity.PARTIAL_MOLAR_ENTHALPY, observation_id
        assert QUANTITY_UNITS[quantity] == "kJ_per_declared_mol_basis"
        assert row.admission.status is AdmissionStatus.ADMITTED, observation_id
        assert row.identity.species.formula == species, observation_id
        assert row.identity.species.phase.value.value == "l", observation_id
        assert row.identity.temperature_K.is_unknown, observation_id
        assert row.identity.total_pressure_Pa.is_unknown, observation_id
        expected_condition_keys = {"temperature_K", "fO2_log", "composition"}
        if atmosphere is not None:
            expected_condition_keys.add("atmosphere")
        assert set(row.point_conditions) == expected_condition_keys, observation_id
        assert row.point_conditions["temperature_K"].state.is_unknown, observation_id
        assert row.point_conditions["fO2_log"].state.is_unknown, observation_id
        composition = row.point_conditions["composition"].state
        assert composition.is_value, observation_id
        assert composition.value.basis == "printed_mole_fraction", observation_id
        assert dict(composition.value.components) == {
            "KO0.5": x_ko05,
            "SiO2": x_sio2,
        }, observation_id
        assert row.identity.composition.is_value, observation_id
        assert row.identity.composition.value == composition.value, observation_id
        if atmosphere is not None:
            atmosphere_condition = row.point_conditions["atmosphere"].state
            assert atmosphere_condition.is_value, observation_id
            assert atmosphere_condition.value == atmosphere, observation_id

    unavailable = {key for key, row in rows.items() if row.value.kind is ValueKind.UNAVAILABLE}
    assert len(unavailable) == 6
    assert unavailable == {
        "eliezer_howald_1978_K1175_1p00455",
        "eliezer_howald_1978_K1175_0p99658",
        "eliezer_howald_1978_K1623_lt_0p99526",
        "eliezer_howald_1978_K1623_0p993",
        "eliezer_howald_1978_K_approx_0p98",
        "eliezer_howald_1978_table1_x0390_excess_enthalpy_at_1500k",
    }
    unknown_quantity = {
        key for key, row in rows.items() if row.identity.quantity.is_unknown
    }
    assert unknown_quantity == {
        "eliezer_howald_1978_K1175_1p00455",
        "eliezer_howald_1978_K1175_0p99658",
        "eliezer_howald_1978_K1623_lt_0p99526",
        "eliezer_howald_1978_K1623_0p993",
        "eliezer_howald_1978_K_approx_0p98",
        "eliezer_howald_1978_table1_x0390_excess_enthalpy_at_1500k",
    }
    assert all(
        row.identity.species is not None and not row.identity.species.phase.is_unknown
        for row in rows.values()
    )

    for observation_id, row in rows.items():
        raw_conditions = source[observation_id]["point_conditions"]
        assert {"temperature_K", "fO2_log", "total_pressure_Pa", "composition"} <= set(raw_conditions)
        assert raw_conditions["total_pressure_Pa"]["state"]["tag"] == "unknown"
        assert raw_conditions["fO2_log"]["state"]["tag"] == "unknown"
        assert row.point_conditions["temperature_K"] is not None
        assert row.identity.total_pressure_Pa is None or not row.identity.total_pressure_Pa.is_value
        assert row.identity.fO2_Pa is None or not row.identity.fO2_Pa.is_value
        if raw_conditions["composition"]["state"]["tag"] == "value":
            assert row.identity.composition.is_value, observation_id
        else:
            assert not row.identity.composition.is_value, observation_id

    enthalpy_ids = {
        key for key, observation in source.items()
        if observation["values"].get("quantity") == "partial_molar_enthalpy"
    }
    assert len(enthalpy_ids) == 5
    assert enthalpy_ids == set(expected_enthalpies)
    assert {
        observation_id: source[observation_id]["units"]
        for observation_id in enthalpy_ids
    } == {
        "eliezer_howald_1978_table1_x021537_hm827": "kcal mol-1",
        "eliezer_howald_1978_table1_x028548_hm632": "kcal mol-1",
        "eliezer_howald_1978_table1_x033497_hm594": "kcal mol-1",
        "eliezer_howald_1978_table1_x034025_hm630": "kcal mol-1",
        "eliezer_howald_1978_hbar2_x0297": "cal mol-1",
    }
    for observation_id in enthalpy_ids:
        values = source[observation_id]["values"]
        assert values["units_as_printed"] in {"kcal mol-1", "cal mol-1"}
        assert "partial_molar_enthalpy_kJ_mol-1" not in values
    hbar2 = source["eliezer_howald_1978_hbar2_x0297"]
    assert hbar2["uncertainty"]["basis"] == "cal mol-1"
    excess_id = "eliezer_howald_1978_table1_x0390_excess_enthalpy_at_1500k"
    assert rows[excess_id].identity.quantity.is_unknown
    assert rows[excess_id].value.kind is ValueKind.UNAVAILABLE


def test_activity_reference_and_method_evidence():
    doc, rows, migrator = _migrated()
    source = _source_observations(doc)

    ko_id = "eliezer_howald_1978_tridymite_ko05_activity_1743"
    ko_source = source[ko_id]
    ko_values = ko_source["values"]
    assert ko_values["activity_as_printed"] == "0.7157 × 10^-6"
    printed_definition = (
        "With either set of equilibrium constants for tridymite, these data "
        "give a partial molal enthalpy of KO0.5 in tridymite of about "
        "−36 kcal mol−1. If the entropy of solution of KO0.5 is "
        "approximately ideal and H̄1 = −36, the solubility of KO0.5 in "
        "tridymite at 1743 K (activity of KO0.5(s) = 0.7157 × 10^-6) will be "
        "a mole fraction of about 0.0234."
    )
    assert ko_source["standard_state_as_printed"] == (
        f'"{printed_definition}"'
    )
    assert ko_values["derivation"]["method"]["state"]["value"] == printed_definition
    standard_state = ko_source["standard_state"]["state"]["value"]
    assert standard_state["convention"] == "raoultian_pure_endmember"
    assert standard_state["endmember"]["formula"] == "KO0.5"
    assert standard_state["endmember"]["phase"] == {"tag": "value", "value": "cr"}
    assert standard_state["endmember"]["polymorph"]["tag"] == "unknown"
    assert ko_source["standard_state"]["inferred"] is False
    assert ko_source["standard_state"]["locator"]["published_page"] == 1025
    assert "Table III" in ko_source["standard_state"]["note"]
    ko_row = rows[ko_id]
    assert ko_row.identity.reference_state.is_value
    assert (
        ko_row.identity.reference_state.value.convention
        is ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER
    )
    assert ko_row.identity.reference_state.value.endmember.phase.value is Phase.CR
    assert ko_row.evidence.class_.value is EvidenceClass.MODEL_DERIVED
    assert ko_row.derivation is not None
    assert ko_row.derived_from == (
        "eliezer-howald-1978-potassium-silicate-vapor-pressure::context::eliezer_howald_1978_table3_standard_state_context",
        "eliezer-howald-1978-potassium-silicate-vapor-pressure::context::eliezer_howald_1978_table4_redlich_kister_coefficients_context",
        "eliezer-howald-1978-potassium-silicate-vapor-pressure::context::eliezer_howald_1978_tridymite_solubility_context",
    )

    phase_diagram_ids = (
        "eliezer_howald_1978_phase_diagram_x0102_loggamma2",
        "eliezer_howald_1978_phase_diagram_x0297_loggamma2",
        "eliezer_howald_1978_phase_diagram_x0102_sio2_activity",
        "eliezer_howald_1978_phase_diagram_x0297_sio2_activity",
    )
    phase_diagram_quote = (
        '"Log γ2 is known at several temperatures and compositions from the '
        'phase diagram measurements."'
    )
    assert len(phase_diagram_ids) == 4
    for observation_id in phase_diagram_ids:
        observation = source[observation_id]
        values = observation["values"]
        assert values["method_as_printed"] == phase_diagram_quote
        assert values["method_class"] == "quoted_attributed"
        assert values["attribution"] == (
            "Phase-diagram measurements, reference 15, as cited by Eliezer et al."
        )
        assert "standard_state" not in observation
        assert rows[observation_id].evidence.class_.value is EvidenceClass.QUOTED_ATTRIBUTED
    assert source[phase_diagram_ids[2]]["values"]["activity"] == "0.94293"

    gibbs_duhem_id = "eliezer_howald_1978_gibbs_duhem_x0293_loggamma2"
    gibbs_source = source[gibbs_duhem_id]
    assert gibbs_source["values"]["method_class"] == "model_derived"
    assert "Gibbs-Duhem integration" in gibbs_source["values"]["derivation"]["relation"]
    assert rows[gibbs_duhem_id].evidence.class_.value is EvidenceClass.MODEL_DERIVED
    assert rows[gibbs_duhem_id].derived_from == (
        "eliezer-howald-1978-potassium-silicate-vapor-pressure::context::eliezer_howald_1978_table4_redlich_kister_coefficients_context",
    )
    assert migrator.result.validation is not None
    assert migrator.result.validation.hard_issues == ()
    assert len(rows) == 17
    # The six activity rows stay admitted. Partial-molar-enthalpy migration
    # admits the five printed enthalpy rows on top of that census.
    assert {
        key for key, row in rows.items()
        if row.admission.status is AdmissionStatus.ADMITTED
    } == {
        "eliezer_howald_1978_gibbs_duhem_x0293_loggamma2",
        "eliezer_howald_1978_hbar2_x0297",
        "eliezer_howald_1978_phase_diagram_x0102_loggamma2",
        "eliezer_howald_1978_phase_diagram_x0102_sio2_activity",
        "eliezer_howald_1978_phase_diagram_x0297_loggamma2",
        "eliezer_howald_1978_phase_diagram_x0297_sio2_activity",
        "eliezer_howald_1978_table1_x021537_hm827",
        "eliezer_howald_1978_table1_x028548_hm632",
        "eliezer_howald_1978_table1_x033497_hm594",
        "eliezer_howald_1978_table1_x034025_hm630",
        "eliezer_howald_1978_tridymite_ko05_activity_1743",
    }
    assert sum(row.admission.status is AdmissionStatus.REJECTED for row in rows.values()) == 0
    assert {
        key for key, row in rows.items()
        if row.admission.status is AdmissionStatus.PENDING
    } == {
        "eliezer_howald_1978_K1175_0p99658",
        "eliezer_howald_1978_K1175_1p00455",
        "eliezer_howald_1978_K1623_0p993",
        "eliezer_howald_1978_K1623_lt_0p99526",
        "eliezer_howald_1978_K_approx_0p98",
        "eliezer_howald_1978_table1_x0390_excess_enthalpy_at_1500k",
    }


def test_activity_evidence_mutation_fails(tmp_path, monkeypatch):
    assert_extract_source_mutation_fails(
        EXTRACT,
        "method_class: model_derived\n        derivation:\n          relation: >-\n            The authors use their Redlich-Kister",
        "method_class: author_derived\n        derivation:\n          relation: >-\n            The authors use their Redlich-Kister",
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        assertion=test_activity_reference_and_method_evidence,
    )


def test_ko05_printed_reference_mutation_fails(tmp_path, monkeypatch):
    assert_extract_source_mutation_fails(
        EXTRACT,
        "            approximately ideal and H̄1 = −36, the solubility of KO0.5 in",
        "            approximately ideal and H̄1 = −35, the solubility of KO0.5 in",
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        assertion=test_activity_reference_and_method_evidence,
    )


def test_ko05_derivation_method_mutation_fails(tmp_path, monkeypatch):
    assert_extract_source_mutation_fails(
        EXTRACT,
        "                approximately ideal and H̄1 = −36, the solubility of KO0.5 in",
        "                approximately ideal and H̄1 = −35, the solubility of KO0.5 in",
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        assertion=test_activity_reference_and_method_evidence,
    )


def test_interior_activity_mutation_fails(tmp_path, monkeypatch):
    assert_extract_source_mutation_fails(
        EXTRACT,
        "activity: '0.94293'",
        "activity: '0.94294'",
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        assertion=test_eliezer_howald_source_cells_and_render_pins,
    )


_FIGURE1_POINT01_MEASURED_PA = Decimal("10.61003001312573952282906682")
_FIGURE1_POINT01_RESIDUAL_DEX = Decimal("-0.02571661241373064")


def _assert_figure1_point01_numeric_pin(row, residual, candidate):
    assert candidate is not None
    assert quantity_token(row.identity) is Quantity.P_PARTIAL
    assert row.identity.temperature_K.value == Decimal(
        "1876.172607879924953095684803"
    )
    assert row.value.point == _FIGURE1_POINT01_MEASURED_PA
    assert candidate.value.point == Decimal("10")
    assert residual.numeric is not None
    assert residual.numeric.value == _FIGURE1_POINT01_RESIDUAL_DEX


def _assert_figure1_method_default_is_typed(row):
    assert row.provenance["defaulted_fields"] == ("method", "unit", "log base")


@pytest.mark.xdist_group("eliezer_figure1_scoring")
def test_eliezer_figure1_score_preset_produces_flagged_numeric_residuals(
    _eliezer_figure1_score_context, request
):
    context, fixture_build_cpu = _eliezer_figure1_score_context
    request.node.user_properties.append(
        ("fixture_build_cpu_seconds", f"{fixture_build_cpu:.6f}")
    )
    rows = _scored_figure1_points(context)

    assert len(rows) == 11
    point01 = None
    for row in rows:
        assert quantity_token(row.identity) is Quantity.P_PARTIAL
        assert row.identity.species.formula == "K"
        assert row.identity.species.phase.value is Phase.G
        assert row.uncertainty.kind.value == "printed"
        _assert_figure1_method_default_is_typed(row)
        assert (
            context.experiments[row.experiment_id].method.value
            is MethodToken.STATIC_EQUILIBRIUM
        )
        predicted_pa = (
            Decimal("10")
            if row.provenance["source_context_id"].endswith("point01_context")
            else row.value.point * Decimal("1.1")
        )
        residual, candidate = compile_residual(
            row,
            Engine.INTERNAL_ANALYTICAL,
            context=context,
            prediction=_figure1_numeric_prediction(row, predicted_pa),
        )

        assert candidate is not None
        assert residual.rail is Rail.VAPOUR
        assert residual.numeric is not None
        assert residual.refusal is None
        assert residual.numeric.decision_band is not None
        assert residual.numeric.decision_band.band_basis == "row_printed"
        assert residual.numeric.decision_band.value == Decimal(
            "0.07839855938160216"
        )
        assert (
            score_module.FLAGGED_STRATUM_FIGURE_ONLY
            in score_module.flagged_strata(residual.notices)
        )
        default_notice = next(
            notice
            for notice in residual.notices
            if notice.kind is NoticeKind.FIGURE_ONLY
            and "defaulted fields=method, unit, log base" in notice.reason
        )
        assert "unprinted in source; default per d-460" in default_notice.reason
        assert "default=method=STATIC_EQUILIBRIUM" in default_notice.reason
        assert (
            "vapour-rail equilibrium-comparison convention only"
            in default_notice.reason
        )
        assert "atomic absorption through an orifice" in default_notice.reason
        assert (
            "methods locator=text/eliezer-howald-1978-potassium-silicate-vapor-pressure/"
            "pdftotext-layout.txt:93-97"
        ) in default_notice.reason
        assert "authority=extrapolated" in default_notice.reason
        assert default_notice.authority is Authority.EXTRAPOLATED
        if row.provenance["source_context_id"].endswith("point01_context"):
            point01 = (row, residual, candidate)

    assert point01 is not None
    _assert_figure1_point01_numeric_pin(*point01)


@pytest.mark.xdist_group("eliezer_figure1_scoring")
def test_eliezer_figure1_point_pin_fails_when_log_default_mutates_to_ln(
    _eliezer_figure1_score_context, request
):
    context, fixture_build_cpu = _eliezer_figure1_score_context
    request.node.user_properties.append(
        ("fixture_build_cpu_seconds", f"{fixture_build_cpu:.6f}")
    )
    original = next(
        row
        for row in _scored_figure1_points(context)
        if row.provenance["source_context_id"].endswith("point01_context")
    )
    original_residual, original_candidate = compile_residual(
        original,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        prediction=_figure1_numeric_prediction(original, Decimal("10")),
    )
    _assert_figure1_point01_numeric_pin(
        original, original_residual, original_candidate
    )

    missing_method_default = replace(
        original,
        provenance={
            **original.provenance,
            "defaulted_fields": ("unit", "log base"),
        },
    )
    with pytest.raises(AssertionError):
        _assert_figure1_method_default_is_typed(missing_method_default)

    with patch.object(score_module, "_ELIEZER_FIGURE1_DEFAULT_LOG_BASE", "ln"):
        _, mutated_rows = score_module._eliezer_howald_figure1_scoring_preset(
            context.root,
            works=context.works,
            experiments=context.experiments,
            tokens=(SID,),
        )
        mutated = mutated_rows[original.observation_id]
        mutated_context = replace(
            context,
            observations={
                **context.observations,
                mutated.observation_id: mutated,
            },
        )
        mutated_residual, mutated_candidate = compile_residual(
            mutated,
            Engine.INTERNAL_ANALYTICAL,
            context=mutated_context,
            prediction=_figure1_numeric_prediction(mutated, Decimal("10")),
        )
        assert mutated_residual.numeric is not None
        assert mutated_residual.numeric.value != _FIGURE1_POINT01_RESIDUAL_DEX
        with pytest.raises(AssertionError):
            _assert_figure1_point01_numeric_pin(
                mutated, mutated_residual, mutated_candidate
            )


_ELIEZER_LIQUID_SILICA_ACTIVITY_IDS = frozenset(
    {
        "eliezer_howald_1978_phase_diagram_x0102_loggamma2",
        "eliezer_howald_1978_phase_diagram_x0297_loggamma2",
        "eliezer_howald_1978_phase_diagram_x0102_sio2_activity",
        "eliezer_howald_1978_phase_diagram_x0297_sio2_activity",
        "eliezer_howald_1978_gibbs_duhem_x0293_loggamma2",
    }
)
_ELIEZER_LIQUID_SILICA_ACTIVITY_OUT_OF_BAND_IDS = frozenset(
    {
        "eliezer_howald_1978_phase_diagram_x0297_loggamma2",
        "eliezer_howald_1978_phase_diagram_x0297_sio2_activity",
    }
)


@pytest.fixture(scope="module")
def _eliezer_liquid_silica_activity_score_context():
    return load_score_context(sources=(SID,))


def _assert_eliezer_liquid_silica_activity_scores(context: ScoreContext) -> None:
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        rail=Rail.MELT_ACTIVITY,
        include_diagnostics=False,
    )
    scored = {
        residual.reference.rsplit("::", 1)[-1]: residual
        for residual in residuals
        if residual.reference.rsplit("::", 1)[-1]
        in _ELIEZER_LIQUID_SILICA_ACTIVITY_IDS
    }
    assert set(scored) == _ELIEZER_LIQUID_SILICA_ACTIVITY_IDS
    for observation_id, residual in scored.items():
        assert residual.rail is Rail.MELT_ACTIVITY, observation_id
        assert residual.execution.state is ExecutionState.PRODUCED, observation_id
        assert residual.status is ResidualStatus.NO_BAND, observation_id
        assert residual.numeric is not None, observation_id
        assert residual.candidate is not None, observation_id
        assert residual.refusal is None, observation_id
        assert any(
            notice.kind is NoticeKind.INPUT_OMITTED
            and "Raoultian pure liquid SiO2 reference state" in notice.reason
            and "original reason:" in notice.reason
            for notice in residual.notices
        ), observation_id
        if observation_id in _ELIEZER_LIQUID_SILICA_ACTIVITY_OUT_OF_BAND_IDS:
            assert any(
                notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
                for notice in residual.notices
            ), observation_id


def test_eliezer_liquid_silica_activity_rows_score_on_production_path(
    _eliezer_liquid_silica_activity_score_context,
) -> None:
    _assert_eliezer_liquid_silica_activity_scores(
        _eliezer_liquid_silica_activity_score_context
    )


def test_eliezer_liquid_silica_parent_oxide_basis_mutation_breaks_production_score(
    _eliezer_liquid_silica_activity_score_context,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.chemistry import structural_activity

    monkeypatch.setattr(
        structural_activity,
        "normalize_formula_unit_moles",
        lambda component_moles: (dict(component_moles), ()),
    )
    with pytest.raises(AssertionError):
        _assert_eliezer_liquid_silica_activity_scores(
            _eliezer_liquid_silica_activity_score_context
        )


def _install_figure1_cell(monkeypatch, calls, *, status, gas_pa):
    """Stand in for the battery cell. The oxygen decision still runs for real."""

    def _open(name):
        return type(
            "Handle",
            (),
            {"name": name, "available": True, "unavailable_reason": None},
        )()

    def _cell(handle, _pot, *, po2, **_kwargs):
        calls.append((str(handle.name), po2.mode, po2.po2_bar))
        pressures = {} if gas_pa is None else {"K": gas_pa}
        return type(
            "Cell",
            (),
            {
                "status": status,
                "refusal_reason": None if status == "ok" else "census_stop",
                "melt_activities": {},
                "melt_activity_coefficients": {},
                "gas_partial_pressures_Pa": pressures,
                "hostname": "test",
                "exit_code": 0,
                "exit_signal": None,
                "notices": [],
                "engine_reason": None,
                "authority": None,
            },
        )()

    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.open_battery_engine",
        _open,
    )
    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.equilibrate_cell",
        _cell,
    )


def _figure1_resolved_fo2(experiment, row):
    """The ladder call the scorer makes on the engine oxide basis.

    The printed identity stays KO0.5. Oxygen resolution receives the
    projected K2O map, with wt still unset so the ladder mass-converts it.
    """

    from simulator.battery.fo2_ladder import resolve_row_fo2

    return resolve_row_fo2(
        experiment,
        None,
        row,
        composition=score_module._eliezer_figure1_engine_basis(
            row.identity.composition.value
        ),
        temperature_K=float(row.identity.temperature_K.value),
        quantity=Quantity.P_PARTIAL,
    )


@pytest.mark.xdist_group("eliezer_figure1_scoring")
def test_eliezer_figure1_production_score_commands_printed_argon_tier4(
    _eliezer_figure1_score_context, monkeypatch, request
):
    """score_store compiles these rows with no stub prediction.

    The source-local tests pass a prediction that already has a number and an
    fO2, so they never enter the oxygen decision. The preset experiment must
    carry the printed argon atmosphere. That named carrier blocks congruent
    effusion closure, and the unprinted pO2 is the ladder's tier-4 default.
    """

    from simulator.diagnostic_helpers.binary_pot_battery import PO2_COMMANDED

    context, fixture_build_cpu = _eliezer_figure1_score_context
    request.node.user_properties.append(
        ("fixture_build_cpu_seconds", f"{fixture_build_cpu:.6f}")
    )
    rows = _scored_figure1_points(context)
    assert len(rows) == 11
    experiment = context.experiments[rows[0].experiment_id]
    sweep = experiment.pressure_environment.sweep_gas
    assert sweep.state.is_value
    assert sweep.state.value.species == "argon"
    assert sweep.state.value.flow_sccm.is_unknown
    assert sweep.state.value.partial_pressure_Pa.is_unknown
    assert sweep.locator is not None
    assert sweep.locator.published_page == 1022
    assert sweep.locator.page == 2
    assert sweep.locator.section is None
    assert sweep.locator.paragraph == (
        "first full left-column paragraph, above the Experimental Section"
    )
    assert all(row.experiment_id == experiment.experiment_id for row in rows)

    calls: list[tuple[str, str, float | None]] = []
    _install_figure1_cell(monkeypatch, calls, status="ok", gas_pa=1.0)

    for row in rows:
        _assert_figure1_method_default_is_typed(row)
        resolved = _figure1_resolved_fo2(experiment, row)
        assert resolved is not None
        assert resolved.closure is False
        assert resolved.tier == 4
        assert resolved.route == "intrinsic_melt_fO2"
        assert resolved.borrowed is True
        before = len(calls)
        residual, candidate = compile_residual(
            row,
            Engine.INTERNAL_ANALYTICAL,
            context=context,
        )
        assert len(calls) == before + 1
        name, mode, bar = calls[-1]
        assert name == "internal-analytical"
        assert mode == PO2_COMMANDED
        expected_bar = (
            resolved.po2_bar
            if resolved.po2_bar is not None
            else 10.0 ** resolved.log10_fO2_bar
        )
        assert bar == pytest.approx(expected_bar)
        assert residual.refusal is None
        assert residual.numeric is not None
        assert candidate is not None
        assert candidate.value.point == Decimal("1.0")
        assert any(
            notice.kind is NoticeKind.FIGURE_ONLY
            and "defaulted fields=method, unit, log base" in notice.reason
            for notice in residual.notices
        )
        assert any(
            notice.reason.startswith("fo2_tier=4;")
            and "route=intrinsic_melt_fO2" in notice.reason
            and notice.reason.endswith("borrowed")
            for notice in residual.notices
        )

    openimcc_before = len(calls)
    openimcc_residual, openimcc_candidate = compile_residual(
        rows[0],
        Engine.OPENIMCC,
        context=context,
    )
    assert len(calls) == openimcc_before + 1
    assert calls[-1][0] == "openimcc"
    assert calls[-1][1] == PO2_COMMANDED
    assert calls[-1][2] == pytest.approx(calls[0][2])
    assert openimcc_residual.refusal is None
    assert openimcc_residual.numeric is not None
    assert openimcc_candidate is not None

    before = len(calls)
    magemin_residual, _magemin_candidate = compile_residual(
        rows[0],
        Engine.MAGEMIN,
        context=context,
    )
    assert len(calls) == before
    assert magemin_residual.refusal is not None
    assert magemin_residual.refusal.reason is RefusalReason.UNSUPPORTED
    assert magemin_residual.refusal.detail["reason"] == "engine_missing_observable"
    assert magemin_residual.refusal.detail["observable"] == "vapour species"


@pytest.mark.xdist_group("eliezer_figure1_scoring")
def test_eliezer_figure1_carrier_check_mutation_restores_effusion_refusal(
    _eliezer_figure1_score_context, monkeypatch, request
):
    """Turning the carrier check off restores the scorecard refusal.

    AlphaMELTS runs the vapour oxygen-balance solver in the scorer. With the
    printed argon atmosphere attached, that solver does not run. Forcing
    ``_has_carrier_gas`` false is the pre-fix rule, and the residual reason is
    again ``oxygen_balance_no_admitted_bracket``.
    """

    context, fixture_build_cpu = _eliezer_figure1_score_context
    request.node.user_properties.append(
        ("fixture_build_cpu_seconds", f"{fixture_build_cpu:.6f}")
    )
    row = _scored_figure1_points(context)[0]
    experiment = context.experiments[row.experiment_id]
    assert experiment.pressure_environment.sweep_gas.state.value.species == "argon"
    monkeypatch.setattr(
        "simulator.battery.fo2_ladder._has_carrier_gas",
        lambda _experiment: False,
    )
    calls: list[tuple[str, str, float | None]] = []
    _install_figure1_cell(monkeypatch, calls, status="refusal", gas_pa=None)
    residual, candidate = compile_residual(
        row,
        Engine.ALPHAMELTS,
        context=context,
    )
    assert len(calls) > 1
    assert candidate is None
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.UNSUPPORTED
    assert (
        residual.refusal.detail["reason"]
        == "oxygen_balance_no_admitted_bracket"
    )


_ELIEZER_WORK_ID = (
    "07b2dd7fe5b6e51182573eea8b8cb3842e95d59e4c8965e658f1868c3e6cdfda"
)
_FIGURE1_ARGON_PARAGRAPH = (
    "first full left-column paragraph, above the Experimental Section"
)
_FIGURE1_COMPOSITION_REFUSALS = frozenset(
    {
        "forbidden_species",
        "internal_analytical_invalid_composition",
        "imcc_component_outside_domain",
        "KO0.5",
    }
)


def _figure1_production_tree(tmp_path, mutate=None):
    """Source-filtered store: the Eliezer extract, its v2 rows, and its work."""

    root = tmp_path / "tree"
    for folder, stem in (
        ("extracts", SID),
        ("extracts-v2", SID),
        ("works", _ELIEZER_WORK_ID),
    ):
        relative = Path("data/literature") / folder / f"{stem}.yaml"
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        source = ROOT / relative
        if folder == "extracts" and mutate is not None:
            document = yaml.safe_load(source.read_text(encoding="utf-8"))
            mutate(document)
            target.write_text(
                yaml.safe_dump(document, sort_keys=False),
                encoding="utf-8",
            )
        else:
            target.symlink_to(source)
    return root


def _figure1_context_rows(document):
    return [
        row
        for group in document["species"].values()
        for row in group.get("context") or []
        if isinstance(row, dict)
    ]


def _drop_one_point_atmosphere(document):
    for row in _figure1_context_rows(document):
        if row.get("observation_id") == "eliezer_howald_1978_figure1_point01_context":
            row["values"].pop("atmosphere_as_printed")


def _conflict_located_furnace_atmosphere(document):
    for row in _figure1_context_rows(document):
        if row.get("observation_id") == "eliezer_howald_1978_vapor_pressure_method_context":
            row["values"]["atmosphere_as_printed"] = "helium"


def _agree_unknown_furnace_atmosphere(document):
    for row in _figure1_context_rows(document):
        observation_id = row.get("observation_id")
        if observation_id == "eliezer_howald_1978_vapor_pressure_method_context":
            row["values"]["atmosphere_as_printed"] = "not reported"
        if observation_id == "eliezer_howald_1978_figure1_context":
            row["values"]["common_conditions"]["atmosphere_as_printed"] = "not reported"


def _agree_unrecognized_single_word_furnace_atmosphere(document):
    for row in _figure1_context_rows(document):
        values = row.get("values")
        if not isinstance(values, dict):
            continue
        if "atmosphere_as_printed" in values:
            values["atmosphere_as_printed"] = "unavailable"
        common = values.get("common_conditions")
        if isinstance(common, dict) and "atmosphere_as_printed" in common:
            common["atmosphere_as_printed"] = "unavailable"


def _casefold_variant_furnace_atmosphere(document):
    for row in _figure1_context_rows(document):
        if row.get("observation_id") == "eliezer_howald_1978_vapor_pressure_method_context":
            row["values"]["atmosphere_as_printed"] = "Argon"


def _erase_furnace_atmosphere(document):
    for row in _figure1_context_rows(document):
        values = row.get("values")
        if not isinstance(values, dict):
            continue
        values.pop("atmosphere_as_printed", None)
        common = values.get("common_conditions")
        if isinstance(common, dict):
            common.pop("atmosphere_as_printed", None)


def _assert_printed_figure1_identity(row):
    composition = row.identity.composition.value
    amounts = dict(composition.components)
    assert set(amounts) == {"KO0.5", "SiO2"}
    assert amounts["KO0.5"] == Decimal("0.1444")
    assert amounts["SiO2"] == Decimal("0.8556")
    assert composition.basis == "printed_mole_fraction"
    assert composition.amount_basis.value == "mole_fraction"
    basis = score_module._eliezer_figure1_engine_basis(composition)
    projected = dict(basis.components)
    assert projected["K2O"] == Decimal("0.0722")
    assert projected["SiO2"] == Decimal("0.8556")
    assert basis.basis == "oxide_formula_unit_moles"
    assert basis.amount_basis.value == "mol_inventory"
    assert sum(projected.values()) == Decimal("0.9278")


def _assert_located_argon(context, rows):
    experiment = context.experiments[rows[0].experiment_id]
    sweep = experiment.pressure_environment.sweep_gas
    assert sweep.state.is_value
    assert sweep.state.value.species == "argon"
    assert sweep.state.value.flow_sccm.is_unknown
    assert sweep.state.value.partial_pressure_Pa.is_unknown
    assert sweep.locator.published_page == 1022
    assert sweep.locator.paragraph == _FIGURE1_ARGON_PARAGRAPH
    assert sweep.locator.section is None
    assert all(
        not any(
            notice.reason.startswith("d-460 stated default: furnace atmosphere")
            for notice in row.notices
        )
        for row in rows
    )


def _assert_figure1_production_outcomes(context):
    """load_score_context rows, scored by score_store on the real cell path."""

    rows = _scored_figure1_points(context)
    assert len(rows) == 11
    ids = {row.observation_id for row in rows}
    _assert_located_argon(context, rows)
    for row in rows:
        _assert_figure1_method_default_is_typed(row)
        _assert_printed_figure1_identity(row)
    engines = (Engine.INTERNAL_ANALYTICAL, Engine.ALPHAMELTS, Engine.OPENIMCC)
    census = {}
    for engine in engines:
        residuals, _candidates = score_module.score_store(
            context, engines=(engine,), rail=Rail.VAPOUR
        )
        figure = [residual for residual in residuals if residual.reference in ids]
        assert len(figure) == 11, engine
        assert not score_module._measured_residuals(figure, context), engine
        buckets = census.setdefault(engine.value, {})
        for residual in figure:
            detail = residual.refusal.detail if residual.refusal is not None else {}
            reason = None if not detail else detail.get("reason")
            assert reason not in _FIGURE1_COMPOSITION_REFUSALS, (engine, reason)
            # Unavailable detail text differs by install. A called cell that
            # names the printed KO0.5 key is still a composition refusal.
            if (
                residual.refusal is None
                or residual.refusal.reason is not RefusalReason.ATTEMPTED_UNAVAILABLE
            ):
                composition_text = " ".join(
                    str(detail.get(key) or "")
                    for key in ("reason", "refusal_reason", "engine_reason")
                )
                assert not any(
                    token in composition_text
                    for token in _FIGURE1_COMPOSITION_REFUSALS
                ), (engine, composition_text)
            if residual.numeric is not None:
                assert any(
                    "route=intrinsic_melt_fO2; borrowed" in notice.reason
                    for notice in residual.notices
                ), engine
                source = context.observations[residual.reference]
                phase_record = (source.provenance or {}).get(
                    "measured_condensed_form"
                )
                phase_reason = (
                    None
                    if not isinstance(phase_record, dict)
                    else (phase_record.get("state") or {}).get("reason")
                )
                phase_notices = [
                    notice.reason
                    for notice in residual.notices
                    if score_module.SAMPLE_PHASE_BULK_AS_LIQUID in notice.reason
                    or score_module.SAMPLE_PHASE_BRANCH_UNSETTLED in notice.reason
                ]
                # The caveat owner speaks only for single-liquid engines.
                # AlphaMELTS resolves a liquid from the bulk, so its residual
                # does not carry this notice. The marker stays on the row.
                if engine in score_module.SINGLE_LIQUID_ENGINES:
                    if phase_reason is None:
                        assert phase_notices == [], residual.reference
                    else:
                        assert phase_reason in phase_notices, residual.reference
                        assert any(
                            notice.kind is NoticeKind.ENGINE_MODEL_CAVEAT
                            and notice.reason == phase_reason
                            for notice in residual.notices
                        ), residual.reference
                else:
                    assert phase_notices == [], (engine, residual.reference)
            signature = (
                str(residual.status.value),
                None if residual.refusal is None else residual.refusal.reason.value,
                reason,
                residual.numeric is not None,
            )
            buckets[signature] = buckets.get(signature, 0) + 1
        if engine is Engine.ALPHAMELTS:
            _assert_alphamelts_figure1_census(figure)
    return census


# status, refusal reason, detail reason, numeric present. Count is all 11 rows.
# internal-analytical and openimcc produce flagged numeric mismatches on
# every install. The total-pressure assumption is already on the prediction,
# so an installed AlphaMELTS row is that same flagged mismatch. A missing
# build is attempted_unavailable; the typed token is refusal_reason on a
# cell failure and reason when the handle never opens. A written
# K2O-SiO2 melt at or above 99.0 wt% is the pre-launch token, a third
# accepted outcome. engine_crash, subprocess_died, and identity_unknown
# are not.
_FIGURE1_FLAGGED_NUMERIC_CENSUS = {
    ("mismatch", None, None, True): 11,
}


def _alphamelts_capability_token(detail):
    """Cell-failure token, or the open-time unavailable reason."""

    if not detail:
        return None
    cell_token = detail.get("refusal_reason")
    if cell_token not in (None, ""):
        return str(cell_token)
    open_token = detail.get("reason")
    if open_token not in (None, ""):
        return str(open_token)
    return None


def _assert_alphamelts_figure1_census(residuals):
    """Numeric, unavailable, or the K2O-SiO2 abort token. A crash stays red."""

    assert len(residuals) == 11
    if all(
        residual.numeric is not None
        and residual.refusal is None
        and str(residual.status.value) == "mismatch"
        for residual in residuals
    ):
        return
    if all(
        residual.numeric is None
        and residual.refusal is not None
        and residual.refusal.reason is RefusalReason.ATTEMPTED_UNAVAILABLE
        and _alphamelts_capability_token(residual.refusal.detail) == "unavailable"
        for residual in residuals
    ):
        return
    domain = ALPHAMELTS_REASON_K2O_SIO2_MELT_ABORTS
    assert domain not in {
        "engine_crash",
        "subprocess_died",
        "identity_unknown",
    }
    assert all(
        residual.numeric is None
        and residual.refusal is not None
        and residual.refusal.reason is RefusalReason.UNSUPPORTED
        and _alphamelts_capability_token(residual.refusal.detail) == domain
        and residual.refusal.detail.get("refusal_reason") == domain
        and residual.refusal.detail.get("exit_signal") in (None, "")
        for residual in residuals
    ), [
        (
            None if residual.refusal is None else residual.refusal.reason.value,
            None if residual.refusal is None else dict(residual.refusal.detail),
        )
        for residual in residuals
    ]


@pytest.mark.xdist_group("eliezer_figure1_scoring")
def test_eliezer_figure1_load_score_context_scores_real_engines(tmp_path):
    context = score_module.load_score_context(
        _figure1_production_tree(tmp_path),
        sources=(SID,),
    )
    census = _assert_figure1_production_outcomes(context)
    assert census["internal-analytical"] == _FIGURE1_FLAGGED_NUMERIC_CENSUS
    assert census["openimcc"] == _FIGURE1_FLAGGED_NUMERIC_CENSUS


@pytest.mark.xdist_group("eliezer_figure1_scoring")
def test_removing_figure1_preset_attachment_breaks_production_regression(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        score_module,
        "_eliezer_howald_figure1_scoring_preset",
        lambda root, *, works, experiments, tokens: ({}, {}),
    )
    context = score_module.load_score_context(
        _figure1_production_tree(tmp_path),
        sources=(SID,),
    )
    with pytest.raises(AssertionError):
        _assert_figure1_production_outcomes(context)


@pytest.mark.xdist_group("eliezer_figure1_scoring")
def test_eliezer_figure1_atmosphere_metadata_loads_with_named_default(tmp_path):
    intact = score_module.load_score_context(
        _figure1_production_tree(tmp_path / "intact"),
        sources=(SID,),
    )
    intact_rows = _scored_figure1_points(intact)
    assert len(intact_rows) == 11
    _assert_located_argon(intact, intact_rows)

    dropped = score_module.load_score_context(
        _figure1_production_tree(tmp_path / "dropped", _drop_one_point_atmosphere),
        sources=(SID,),
    )
    dropped_rows = _scored_figure1_points(dropped)
    assert len(dropped_rows) == 11
    _assert_located_argon(dropped, dropped_rows)

    conflicted = score_module.load_score_context(
        _figure1_production_tree(
            tmp_path / "conflict", _conflict_located_furnace_atmosphere
        ),
        sources=(SID,),
    )
    conflicted_rows = _scored_figure1_points(conflicted)
    assert len(conflicted_rows) == 11
    conflict_sweep = conflicted.experiments[
        conflicted_rows[0].experiment_id
    ].pressure_environment.sweep_gas
    assert conflict_sweep.state.value.species == "argon"
    assert conflict_sweep.locator is None
    assert any(
        notice.reason
        == (
            "d-460 stated default: furnace atmosphere metadata conflicting: "
            "argon, helium; default=argon"
        )
        for notice in conflicted_rows[0].notices
    )

    unknown = score_module.load_score_context(
        _figure1_production_tree(tmp_path / "unknown", _erase_furnace_atmosphere),
        sources=(SID,),
    )
    unknown_rows = _scored_figure1_points(unknown)
    assert len(unknown_rows) == 11
    unknown_sweep = unknown.experiments[
        unknown_rows[0].experiment_id
    ].pressure_environment.sweep_gas
    assert unknown_sweep.state.value.species == (
        score_module._ELIEZER_FIGURE1_DEFAULT_FURNACE_ATMOSPHERE
    )
    assert unknown_sweep.locator is None
    assert any(
        notice.reason
        == (
            "d-460 stated default: furnace atmosphere metadata unknown; "
            "default=argon"
        )
        for notice in unknown_rows[0].notices
    )

    agreed_unknown = score_module.load_score_context(
        _figure1_production_tree(
            tmp_path / "not-reported", _agree_unknown_furnace_atmosphere
        ),
        sources=(SID,),
    )
    agreed_rows = _scored_figure1_points(agreed_unknown)
    assert len(agreed_rows) == 11
    agreed_sweep = agreed_unknown.experiments[
        agreed_rows[0].experiment_id
    ].pressure_environment.sweep_gas
    assert agreed_sweep.state.value.species == "argon"
    assert agreed_sweep.state.value.species != "not reported"
    assert agreed_sweep.locator is None
    assert any(
        notice.reason
        == (
            "d-460 stated default: furnace atmosphere metadata unknown; "
            "default=argon"
        )
        for notice in agreed_rows[0].notices
    )

    single_word = score_module.load_score_context(
        _figure1_production_tree(
            tmp_path / "unavailable",
            _agree_unrecognized_single_word_furnace_atmosphere,
        ),
        sources=(SID,),
    )
    single_rows = _scored_figure1_points(single_word)
    assert len(single_rows) == 11
    single_sweep = single_word.experiments[
        single_rows[0].experiment_id
    ].pressure_environment.sweep_gas
    assert single_sweep.state.value.species == "argon"
    assert single_sweep.state.value.species != "unavailable"
    assert single_sweep.locator is None
    assert any(
        notice.reason
        == (
            "d-460 stated default: furnace atmosphere metadata unknown; "
            "default=argon"
        )
        for notice in single_rows[0].notices
    )

    cased = score_module.load_score_context(
        _figure1_production_tree(
            tmp_path / "cased", _casefold_variant_furnace_atmosphere
        ),
        sources=(SID,),
    )
    cased_rows = _scored_figure1_points(cased)
    assert len(cased_rows) == 11
    _assert_located_argon(cased, cased_rows)


# Figure 4 (folio 1026) reads the equilibrium liquidus near 1710-1720 K
# at bulk X_KO0.5=0.1444. Point 06 (10^4/T = 5.64 ± 0.04, about
# 1761-1786 K) is above that line. Colder open circles are below it.
# No digitized point's band crosses the liquidus. The printed bulk stays
# the input. Equilibrium phase is inferred; folio 1022 does not measure it.
_FIGURE1_HOMOGENEOUS_POINTS = frozenset(
    {
        "eliezer_howald_1978_figure1_point01_context",
        "eliezer_howald_1978_figure1_point02_context",
        "eliezer_howald_1978_figure1_point03_context",
        "eliezer_howald_1978_figure1_point06_context",
    }
)
_FIGURE1_UNSETTLED_POINTS = frozenset()


@pytest.mark.xdist_group("eliezer_figure1_scoring")
def test_eliezer_figure1_phase_branch_notice(tmp_path):
    context = score_module.load_score_context(
        _figure1_production_tree(tmp_path),
        sources=(SID,),
    )
    rows = _scored_figure1_points(context)
    assert len(rows) == 11
    seen = set()
    for row in rows:
        raw_id = row.provenance["source_context_id"]
        seen.add(raw_id)
        record = (row.provenance or {}).get("measured_condensed_form")
        notice = score_module.liquid_model_subsolidus_sample_notice(
            row.identity,
            engine=Engine.INTERNAL_ANALYTICAL,
            experiment=context.experiments[row.experiment_id],
            measured_condensed_form=record,
            origin=row.observation_id,
        )
        if raw_id in _FIGURE1_HOMOGENEOUS_POINTS:
            assert record is None, raw_id
            assert notice is None, raw_id
            continue
        assert isinstance(record, dict), raw_id
        assert record["locator"]["published_page"] == 1026
        assert record["locator"]["figure"] == "4"
        assert notice is not None, raw_id
        assert "Figure 4" in notice.reason
        assert "folio 1026" in notice.reason
        assert "folio 1022 does not measure the phase" in notice.reason
        assert notice.kind is NoticeKind.ENGINE_MODEL_CAVEAT
        assert notice.origin == row.observation_id
        if raw_id in _FIGURE1_UNSETTLED_POINTS:
            assert notice.reason.startswith(
                score_module.SAMPLE_PHASE_BRANCH_UNSETTLED
            ), raw_id
        else:
            assert notice.reason.startswith(
                score_module.SAMPLE_PHASE_BULK_AS_LIQUID
            ), raw_id
        assert notice.reason == record["state"]["reason"]
    assert seen == _FIGURE1_HOMOGENEOUS_POINTS | _FIGURE1_UNSETTLED_POINTS | {
        "eliezer_howald_1978_figure1_point07_context",
        "eliezer_howald_1978_figure1_point08_context",
        "eliezer_howald_1978_figure1_point09_context",
        "eliezer_howald_1978_figure1_point10_context",
        "eliezer_howald_1978_figure1_point11_context",
        "eliezer_howald_1978_figure1_point12_context",
        "eliezer_howald_1978_figure1_point13_context",
    }


@pytest.mark.xdist_group("eliezer_figure1_scoring")
def test_unrecognized_located_phase_does_not_hide_the_other_record(tmp_path):
    context = score_module.load_score_context(
        _figure1_production_tree(tmp_path),
        sources=(SID,),
    )
    row = _scored_figure1_points(context)[0]
    locator = {"published_page": 1022}

    def record(reason):
        return {"state": {"tag": "unknown", "reason": reason}, "locator": locator}

    notice = score_module.liquid_model_subsolidus_sample_notice(
        row.identity,
        engine=Engine.INTERNAL_ANALYTICAL,
        experiment=context.experiments[row.experiment_id],
        measured_condensed_form=record("phase_not_printed_in_source"),
        measured_sample_phase=record("phase_not_stated_in_source"),
        origin=row.observation_id,
    )
    assert notice is not None
    assert notice.reason == score_module.SAMPLE_PHASE_NOT_STATED
