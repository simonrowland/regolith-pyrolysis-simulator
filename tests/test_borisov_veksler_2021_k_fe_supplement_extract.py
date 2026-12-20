"""Migration pins for Borisov and Veksler (2021), supplementary workbook."""

from collections import Counter
import csv
from decimal import Decimal
from pathlib import Path
import re

import pytest
import yaml
from openpyxl import load_workbook

from simulator.battery.enums import NoticeKind
from simulator.battery.migrate import wt_pct_to_mole_fraction
from tests.battery.factories import migrate_one_extract
from tests.helpers.corpus_paths import regolith_corpus_root


ROOT = Path(__file__).resolve().parents[1]
SOURCE_ID = "borisov-veksler-2021-k-fe-supplement"
EXTRACT = ROOT / f"data/literature/extracts/{SOURCE_ID}.yaml"
LESTER_SOURCE_ID = "lester-2012-immiscible-thesis"
LESTER_AUDIT_CSV = (
    regolith_corpus_root()
    / "tables"
    / LESTER_SOURCE_ID
    / "table2-1-starting-composition-cell-audit.csv"
)
SOURCE_XLSX = (
    regolith_corpus_root()
    / "raw"
    / SOURCE_ID
    / f"{SOURCE_ID}.xlsx"
)
# Component rows may carry only the buffer-conversion notices. An absolute
# printed log adds none. CO-CO2 with no ratio is a refusal and adds none.
_BUFFER_CONVERSION_NOTICES = frozenset(
    {
        NoticeKind.BUFFER_RELATIVE_FO2_CONVERTED,
        NoticeKind.BUFFER_CALIBRATION_NOT_PRINTED_CANONICAL_USED,
        NoticeKind.DERIVATION_USES_COMPILATION,
        NoticeKind.OUT_OF_CERTIFIED_BAND,
        NoticeKind.BUFFER_BAND_UNSIZED_BEYOND_ALL_CALIBRATIONS,
        NoticeKind.ENGINE_MODEL_CAVEAT,
    }
)


def _lester_additions(start_row: int) -> dict[str, str]:
    additions = {key: "-" for key in ("H2O", "P", "S", "F", "Cl")}
    if start_row not in {206, 224, 250}:
        additions["H2O"] = "10"
    if 210 <= start_row <= 250:
        additions["P"] = "1"
    if 252 <= start_row <= 284:
        additions["S"] = "2"
    if 286 <= start_row <= 304:
        additions["F"] = "6"
    if start_row == 306:
        additions["Cl"] = "6"
    if start_row == 310:
        additions.update(H2O="10", P="1")
    if start_row == 312:
        additions.update(H2O="10", S="2")
    return additions


@pytest.fixture(scope="module")
def lester_audit_records():
    if not LESTER_AUDIT_CSV.is_file():
        pytest.skip(
            "Lester 2012 Table 2-1 cell audit is not mounted in regolith-corpus"
        )
    with LESTER_AUDIT_CSV.open(encoding="utf-8", newline="") as source:
        return [
            (line_number, row)
            for line_number, row in enumerate(csv.DictReader(source), start=2)
        ]


def _lester_audit_record(records, record_type: str, sample_id: str, component: str):
    return next(
        (line_number, row)
        for line_number, row in records
        if row["record_type"] == record_type
        and row["sample_id"] == sample_id
        and row["component"] == component
    )


def _lester_sample_compositions(records) -> dict[str, dict[str, str]]:
    compositions: dict[str, dict[str, str]] = {}
    for _line_number, row in records:
        if row["record_type"] == "printed_cell" and row["sample_id"].startswith("A-"):
            if row["component"] in {"SiO2", "FeO", "Al2O3", "K2O"}:
                compositions.setdefault(row["sample_id"], {})[
                    row["component"]
                ] = row["value"]
        elif row["record_type"] == "final_composition":
            compositions.setdefault(row["sample_id"], {})[
                row["component"]
            ] = row["value"]
    return compositions


def _lester_audit_value(records, record_type: str, component: str) -> str:
    _line_number, row = _lester_audit_record(
        records, record_type, "An50", component
    )
    return row["value"]


def _assert_component_notices(observation) -> None:
    assert {notice.kind for notice in observation.notices} <= _BUFFER_CONVERSION_NOTICES


def _displayed_cell(cell) -> str:
    value = cell.value
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        match = re.fullmatch(r"0(?:\.(0+))?", cell.number_format)
        if match and match.group(1) is not None:
            return format(value, f".{len(match.group(1))}f")
        return format(value, ".15g")
    return str(value).strip()


@pytest.fixture(scope="module")
def migrated_extract():
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    migrator = migrate_one_extract(ROOT, EXTRACT, index={}, aliases={})
    migrator.finalize()
    return document, migrator.result


def test_locatorless_printed_kbar_migrates_to_identity_with_unit_trail(migrated_extract) -> None:
    _document, result = migrated_extract
    observation = result.observations[
        f"{SOURCE_ID}::borisov_2021_included_row_4_sio2"
    ]
    assert observation.identity.total_pressure_Pa.value == Decimal("100000")
    assert observation.derivation is not None
    assert "kbar_to_Pa" in observation.derivation.relation


@pytest.mark.skipif(not SOURCE_XLSX.is_file(), reason="regolith-corpus workbook is absent")
def test_every_workbook_component_migrates_as_its_printed_point_or_refusal(
    migrated_extract, lester_audit_records
) -> None:
    document, result = migrated_extract
    assert not result.validation.hard_issues
    observations = document["species"]["SiO2"]["observations"]
    assert len(observations) == 10_092

    workbook = load_workbook(SOURCE_XLSX, data_only=True, read_only=False)
    row_counts = Counter()
    lester_compositions = _lester_sample_compositions(lester_audit_records)
    unknown_composition_counts = Counter()
    unknown_temperature_counts = Counter()
    mapped_lester = 0
    numeric = refusals = 0
    source_experiments = {
        item["experiment_id"]: item for item in document["experiments"]
    }
    source_experiment_indices = {
        item["experiment_id"]: index
        for index, item in enumerate(document["experiments"])
    }
    composition_pin_samples = [
        sample
        for sample in document["fidelity_samples"]
        if sample.get("path", "").startswith("experiments[")
    ]
    composition_pins = {sample["path"]: sample for sample in composition_pin_samples}
    checked_composition_pin_paths = set()
    for raw in observations:
        values = raw["values"]
        locator = raw["locator"]
        sheet = locator["table"]
        source_cell = workbook[sheet][locator["record"]]
        row = values["source_row_as_published"]
        formula_as_printed = values["formula_as_published"]
        headers = {
            str(workbook[sheet].cell(3, col).value).strip(): col
            for col in range(1, workbook[sheet].max_column + 1)
            if workbook[sheet].cell(3, col).value is not None
        }
        assert source_cell.row == row
        assert source_cell.value == workbook[sheet].cell(row, headers[formula_as_printed]).value
        assert values["formula"] == ("FeO" if formula_as_printed == "FeOt" else formula_as_printed)
        row_counts[sheet] += 1

        attribution_header = (
            "Reference" if sheet == "natural immiscible liquids" else "Ref."
        )
        attribution_cell = workbook[sheet].cell(row, headers[attribution_header])
        attribution = _displayed_cell(attribution_cell)
        assert values["attribution_as_published"] == attribution
        assert values["attribution"] == attribution

        observation = result.observations[f"{SOURCE_ID}::{raw['observation_id']}"]
        experiment = result.experiments[observation.experiment_id]
        assert experiment.quoted_from is None
        assert experiment.method_inherited_from is None
        assert experiment.sample.initial_composition_inherited_from is None
        assert observation.identity.quantity.value.value == "equilibrium_phase_composition"
        assert observation.identity.species.formula == values["formula"]
        assert observation.identity.species.phase.value.value == "l"
        assert observation.identity.phase_role.value.value == "melt"
        assert observation.identity.subtype.value == "wt_percent"
        assert observation.point_conditions is not None

        initial = experiment.sample.initial_composition
        if attribution == "Lester et al., 2013.":
            assert sheet == "excluded experimental data"
            start_row = row if row % 2 == 0 else row - 1
            run_sample = workbook[sheet].cell(start_row, 1).value
            source_sample = workbook[sheet].cell(row, 1).value
            assert source_sample == (run_sample if row == start_row else None)
            assert values.get("sample_id_as_printed") == (source_sample or "")
            assert raw["experiment"] == f"borisov_2021_excluded_row_{row}"
            assert initial is not None and initial.state.is_value
            expected_composition = {
                formula: Decimal(amount)
                for formula, amount in lester_compositions[run_sample].items()
            }
            expected_engine_composition = wt_pct_to_mole_fraction(expected_composition)
            assert dict(initial.state.value.components) == dict(
                expected_engine_composition.components
            )
            assert observation.identity.composition.is_value
            assert dict(observation.identity.composition.value.components) == dict(
                expected_engine_composition.components
            )
            source_experiment = source_experiments[raw["experiment"]]
            source_components = source_experiment["sample"]["initial_composition"][
                "state"
            ]["value"]["components"]
            assert dict(source_components) == {
                formula: str(amount) for formula, amount in expected_composition.items()
            }
            experiment_index = source_experiment_indices[raw["experiment"]]
            for component_index, (formula, amount) in enumerate(
                source_components
            ):
                pin_path = (
                    f"experiments[{experiment_index}].sample.initial_composition."
                    f"state.value.components[{component_index}][1]"
                )
                pin = composition_pins[pin_path]
                pin_locator = pin["locator"]
                audit_kind = (
                    "final_composition"
                    if run_sample == "An50"
                    and formula in {"SiO2", "Al2O3", "CaO", "Na2O"}
                    else "printed_cell"
                )
                audit_line, audit_cell = _lester_audit_record(
                    lester_audit_records, audit_kind, run_sample, formula
                )
                assert audit_cell["value"] == str(amount)
                assert pin["value"] == audit_cell["value"]
                assert pin_locator["page"] == 23
                assert pin_locator["folio"] == 9
                assert pin_locator["table"] == "2-1"
                assert pin_locator["row"] == run_sample
                assert pin_locator["column"] == audit_cell["locator_column"]
                assert pin_locator["source_path"] == (
                    "tables/lester-2012-immiscible-thesis/"
                    "table2-1-starting-composition-cell-audit.csv"
                )
                assert pin_locator["line_range"] == f"{audit_line}-{audit_line}"
                checked_composition_pin_paths.add(pin_path)

            additions = raw["starting_additions_as_published"]
            assert additions["basis_as_published"] == "wt% base"
            assert additions["h2o_basis_narrative_as_published"] == "10 wt% total solids"
            additions_locator = additions["source_locator"]
            assert additions_locator["page_range"] == "27-28"
            assert additions_locator["table"] == "2-2"
            assert additions_locator["row_base_as_published"] == run_sample
            start_additions = _lester_additions(start_row)
            assert {key: additions[key] for key in start_additions} == start_additions

            notice_reasons = [notice.reason for notice in observation.notices]
            has_additions = any(amount != "-" for amount in start_additions.values())
            assert any(
                "volatile_additions_excluded_from_engine_composition" in reason
                for reason in notice_reasons
            ) is has_additions
            assert any(
                "mineral_component_converted_from_printed_formula" in reason
                for reason in notice_reasons
            ) is (run_sample == "An50")
            assert any(
                "source_conflict_preserved" in reason for reason in notice_reasons
            ) is (start_row in {206, 224, 250, 306, 312})
            if run_sample == "An50":
                derivation = source_experiment["sample"]["initial_composition_derivation"]
                assert derivation["formula_as_published"] == _lester_audit_value(
                    lester_audit_records, "derived_audit", "formula_as_published"
                )
                assert derivation["formula_molar_mass_g_mol"] == _lester_audit_value(
                    lester_audit_records, "derived_audit", "formula_molar_mass_g_mol"
                )
                assert derivation["oxide_molar_masses_g_mol"] == {
                    row["component"].split(":", 1)[1]: row["value"]
                    for _line, row in lester_audit_records
                    if row["record_type"] == "derived_audit"
                    and row["component"].startswith("oxide_molar_mass_g_mol:")
                }
                assert derivation["oxide_units_per_formula"] == {
                    row["component"].split(":", 1)[1]: row["value"]
                    for _line, row in lester_audit_records
                    if row["record_type"] == "derived_audit"
                    and row["component"].startswith("oxide_units_per_formula:")
                }
                assert derivation[
                    "contributions_wt_percent_from_1_3_wt_percent_An50"
                ] == {
                    row["component"]: row["value"]
                    for _line, row in lester_audit_records
                    if row["record_type"] == "derived_contribution"
                }
                assert derivation["contribution_sum_wt_percent"] == _lester_audit_value(
                    lester_audit_records, "derived_audit", "contribution_sum_wt_percent"
                )
                assert derivation["sum_check"] == _lester_audit_value(
                    lester_audit_records, "derived_audit", "sum_check"
                )
            mapped_lester += 1
        else:
            assert initial is not None and initial.state.is_unknown
            assert "starting_bulk_not_printed_in_borisov_veksler_supplement" in initial.state.reason
            assert attribution in initial.state.reason
            unknown_composition_counts[attribution] += 1

        printed = _displayed_cell(source_cell)
        if isinstance(source_cell.value, (int, float)) and not isinstance(source_cell.value, bool):
            expected = Decimal(printed)
            assert values["admission_status"] == "admitted"
            assert observation.value.kind.value == "point"
            assert observation.value.point == expected
            numeric += 1
        else:
            assert values["admission_status"] == "typed_refusal"
            assert values["printed_cell_as_published"] == printed
            assert "amount is unknown" in values["reason"] or "not a numeric point" in values["reason"]
            assert "component_amount" not in values
            assert observation.value.kind.value == "unavailable"
            refusals += 1

        total_col = headers["Total"]
        total_cell = workbook[sheet].cell(row, total_col)
        total_condition = observation.point_conditions["printed_sum"]
        assert total_condition.state.value == Decimal(_displayed_cell(total_cell))
        assert total_condition.locator.table == sheet
        assert total_condition.locator.record == total_cell.coordinate

        if sheet == "natural immiscible liquids":
            assert observation.identity.temperature_K.is_unknown
            assert observation.identity.total_pressure_Pa.is_unknown
            temperature_condition = observation.point_conditions["temperature_K"]
            assert temperature_condition.state.is_unknown
            assert "temperature_not_printed_in_supplement_natural_liquids_table" in temperature_condition.state.reason
            assert "check_cited_parent_study_for_run_temperature" in temperature_condition.state.reason
            assert attribution in temperature_condition.state.reason
            assert observation.point_conditions["total_pressure_Pa"].state.is_unknown
            unknown_temperature_counts[attribution] += 1
            if observation.value.kind.value == "point":
                _assert_component_notices(observation)
            continue

        temperature_col = headers["T, C"]
        temperature_cell = workbook[sheet].cell(row, temperature_col)
        printed_temperature = Decimal(_displayed_cell(temperature_cell))
        assert observation.identity.temperature_K.value == printed_temperature + Decimal("273.15")
        t_condition = observation.point_conditions["temperature_C_as_published"]
        assert t_condition.state.value == printed_temperature
        assert t_condition.locator.record == temperature_cell.coordinate

        pressure_col = headers["P, kbar"]
        pressure_cell = workbook[sheet].cell(row, pressure_col)
        printed_pressure = Decimal(_displayed_cell(pressure_cell))
        assert observation.identity.total_pressure_Pa.value == printed_pressure * Decimal("100000000")
        p_condition = observation.point_conditions["pressure_as_published"]
        assert p_condition.state.value == printed_pressure
        assert p_condition.locator.record == pressure_cell.coordinate
        assert values["total_pressure_Pa"] == {
            "value": _displayed_cell(pressure_cell),
            "units": "kbar",
        }

        oxygen_col = headers["logfO2"]
        oxygen_cell = workbook[sheet].cell(row, oxygen_col)
        oxygen_text = _displayed_cell(oxygen_cell)
        if oxygen_text:
            try:
                printed_log = Decimal(oxygen_text)
            except (ArithmeticError, ValueError):
                if oxygen_text.strip().casefold() == "in ar":
                    condition = observation.point_conditions["atmosphere"]
                else:
                    condition = observation.point_conditions["fO2_control"]
                assert condition.state.value == oxygen_text
                assert condition.locator.record == oxygen_cell.coordinate
            else:
                log_condition = observation.point_conditions["fO2_log"]
                assert log_condition.state.value == printed_log
                assert log_condition.locator.record == oxygen_cell.coordinate
                assert observation.identity.fO2_Pa.is_value
        else:
            assert not any(key in observation.point_conditions for key in ("fO2_log", "fO2_control", "atmosphere"))
        if observation.value.kind.value == "point":
            _assert_component_notices(observation)

    assert row_counts == Counter({
        "included experimental data": 4_656,
        "excluded experimental data": 4_316,
        "natural immiscible liquids": 1_120,
    })
    assert numeric == 8_737
    assert refusals == 1_355
    assert numeric + refusals == len(observations)
    assert mapped_lester == 1_586
    assert sum(unknown_composition_counts.values()) == 8_506
    assert len(unknown_composition_counts) == 36
    assert sum(unknown_temperature_counts.values()) == 1_120
    assert len(unknown_temperature_counts) == 11
    assert len(composition_pin_samples) == len(composition_pins)
    assert len(composition_pins) == 500
    assert checked_composition_pin_paths == set(composition_pins)
    assert result.observations and len(result.observations) == len(observations)


@pytest.mark.skipif(not SOURCE_XLSX.is_file(), reason="regolith-corpus workbook is absent")
def test_independent_cell_pins_fail_when_source_or_extract_value_is_mutated(
    migrated_extract, lester_audit_records
) -> None:
    document, _result = migrated_extract
    workbook = load_workbook(SOURCE_XLSX, data_only=True, read_only=False)
    pins = (
        ("included experimental data", "G4", "SiO2", "55.8"),
        ("excluded experimental data", "F4", "SiO2", "49.20"),
        ("natural immiscible liquids", "C4", "SiO2", "40.8"),
        ("included experimental data", "J4", "FeOt", "40.1"),
    )
    raw_by_cell = {
        (record["locator"]["table"], record["locator"]["record"]): record
        for record in document["species"]["SiO2"]["observations"]
    }

    def assert_pin(source_value: str, extract_value: str, expected: str) -> None:
        assert source_value == expected
        assert extract_value == expected

    for sheet, cell_ref, _component, expected in pins:
        source_value = _displayed_cell(workbook[sheet][cell_ref])
        record = raw_by_cell[(sheet, cell_ref)]
        extract_value = record["values"]["component_amount"]["value"]
        pin = next(
            sample
            for sample in document["fidelity_samples"]
            if sample.get("locator", {}).get("table") == sheet
            and sample.get("locator", {}).get("record") == cell_ref
        )
        assert pin["value"] == expected
        assert pin["path"] == (
            f"species.SiO2.observations[{record['observation_id']}]"
            ".values.component_amount.value"
        )
        assert_pin(source_value, extract_value, expected)
        with pytest.raises(AssertionError):
            assert_pin(str(Decimal(source_value) + Decimal("1")), extract_value, expected)
        with pytest.raises(AssertionError):
            assert_pin(source_value, str(Decimal(extract_value) + Decimal("1")), expected)

    audit_line, audit_cell = _lester_audit_record(
        lester_audit_records, "printed_cell", "A-1", "SiO2"
    )
    audit_pin = next(
        sample
        for sample in document["fidelity_samples"]
        if sample.get("locator", {}).get("row") == "A-1"
        and sample.get("locator", {}).get("column") == "SiO2"
    )
    assert audit_cell["value"] == audit_pin["value"]
    assert audit_pin["locator"]["line_range"] == f"{audit_line}-{audit_line}"

    def assert_audit_pin(source_value: str, extract_value: str) -> None:
        assert source_value == extract_value

    assert_audit_pin(audit_cell["value"], audit_pin["value"])
    with pytest.raises(AssertionError):
        assert_audit_pin(str(Decimal(audit_cell["value"]) + 1), audit_pin["value"])
    with pytest.raises(AssertionError):
        assert_audit_pin(audit_cell["value"], str(Decimal(audit_pin["value"]) + 1))


@pytest.mark.skipif(not SOURCE_XLSX.is_file(), reason="regolith-corpus workbook is absent")
def test_context_preserves_unlabelled_and_formula_cells(migrated_extract) -> None:
    document, _result = migrated_extract
    context = document["species"]["SiO2"]["context"]
    by_id = {item["observation_id"]: item for item in context}
    unlabelled = by_id[f"{SOURCE_ID.replace('-', '_')}_sheet1_unlabelled_context"]["values"]
    assert unlabelled["cell_count"] == 350
    assert len(unlabelled["cells_as_published"]) == 350
    formula = by_id[f"{SOURCE_ID.replace('-', '_')}_excluded_sheet_formula_context"]["values"]
    assert len(formula["formula_rows_as_published"]) == 22
    assert all(
        cell["formula_as_stored"].startswith("=")
        for row in formula["formula_rows_as_published"]
        for cell in row["cells"]
    )
