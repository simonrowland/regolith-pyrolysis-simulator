from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from simulator.battery.enums import Quantity, ValueKind
from simulator.battery.migrate import Migrator
from tools import validate_literature_extracts as validator


ROOT = Path(__file__).resolve().parents[1]
SOURCE_ID = "morizane-1999-tiox-blast-furnace-slags"
EXTRACT = ROOT / "data/literature/extracts" / f"{SOURCE_ID}.yaml"
SLAG_COMPONENTS = {"CaO", "SiO2", "MgO", "Al2O3", "TiO1.5", "TiO2"}
TEXT_SOURCE = "text/morizane-1999-tiox-blast-furnace-slags/pdftotext-layout.txt"
TEXT_SOURCE_SHA256 = "f679dd4477ea0e48f9918d241b8d41c0019da16bd0640fc31cadd6aec1d199be"


def _observations(document: dict) -> list[tuple[str, dict]]:
    return [
        (formula, row)
        for formula, block in document["species"].items()
        for row in block["observations"]
    ]


def test_table_iii_pins_standard_state_and_fidelity_coverage() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    rows = _observations(document)
    assert len(rows) == 10
    assert {formula: sum(candidate == formula for candidate, _ in rows) for formula in document["species"]} == {
        "TiO1_5": 5,
        "TiO2": 5,
    }

    first = next(row for _, row in rows if row["observation_id"] == "morizane1999_table_iii_row_01_gamma_tio1_5")
    last = next(row for _, row in rows if row["observation_id"] == "morizane1999_table_iii_row_05_gamma_tio2")
    assert first["values"]["gamma"] == "4.03"
    assert first["point_conditions"]["composition"]["state"]["value"]["components"]["CaO"] == "40.99"
    assert last["values"]["gamma"] == "0.21"
    assert last["point_conditions"]["composition"]["state"]["value"]["components"]["TiO2"] == "4.29"

    for _, row in rows:
        assert row["locator"]["page"] == 10
        assert row["locator"]["published_page"] == 37
        assert row["locator"]["table"] == "III"
        assert row["locator"].get("row") and row["locator"].get("column")
        row_line = 519 + int(row["locator"]["row"])
        assert row["locator"].get("line_range") == f"{row_line}-{row_line}"
        comp = row["point_conditions"]["composition"]["state"]["value"]
        assert set(comp["components"]) == SLAG_COMPONENTS
        assert comp["amount_basis"] == "mass_percent"
        assert row["point_conditions"]["temperature_K"]["state"]["value"] == "1773"
        standard_state = row["standard_state"]
        assert standard_state["as_printed"].endswith("pure solid standard states.")
        assert standard_state["state"]["tag"] == "value"
        assert standard_state["state"]["value"]["endmember"]["phase"]["value"] == "cr"
        assert row["titanium_oxide_basis"]["state"]["tag"] == "value"
        treatment = row["titanium_valence_treatment"]["state"]["value"]
        assert "Ti4+" in treatment and "Ti3+" in treatment and "Ti2+" in treatment
        assert "C/CO" in row["oxygen_potential_basis"]["state"]["value"]
        assert "Carbon-saturated iron" in row["metal_phase_as_published"]["state"]["value"]
        assert row["metal_composition_as_published"]["state"]["value"]["components"]
        metal_locator = row["metal_composition_as_published"]["locator"]
        assert metal_locator["source_path"] == TEXT_SOURCE
        assert metal_locator["source_sha256"] == TEXT_SOURCE_SHA256

    samples = document["fidelity_samples"]
    assert len(samples) == 60
    assert not any(".metal_composition_as_published." in sample["path"] for sample in samples)
    assert all(
        sample["locator"]["source_path"] == TEXT_SOURCE
        and sample["locator"]["source_sha256"] == TEXT_SOURCE_SHA256
        for sample in samples
    )
    assert validator.check_all_fidelity_samples_match(document, label=SOURCE_ID) == []
    warnings = validator.fidelity_source_warnings(document, label=SOURCE_ID)
    assert not [warning for warning in warnings if warning.kind == "uncovered_observation"]


def test_isolated_migration_preserves_temperature_composition_and_gamma(tmp_path: Path) -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    copied_extract = tmp_path / EXTRACT.name
    copied_extract.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    migrator = Migrator(root=ROOT, index=None, aliases={})
    migrator._migrate_extract(copied_extract)
    migrator.finalize()
    migrated = [row for row in migrator.result.observations.values() if row.source_id == SOURCE_ID]

    assert len(migrated) == 10
    for row in migrated:
        assert row.identity.quantity.is_value
        assert row.identity.quantity.value is Quantity.ACTIVITY_COEFFICIENT
        assert row.value.kind is ValueKind.POINT
        assert row.identity.temperature_K.is_value
        assert row.identity.temperature_K.value == Decimal("1773")
        temperature = row.point_conditions["temperature_K"]
        assert temperature.locator is not None
        assert temperature.state.is_value
        assert getattr(temperature.state.value, "point", temperature.state.value) == Decimal("1773")
        composition = row.point_conditions["composition"]
        assert composition.locator is not None
        if composition.state.is_value:
            assert composition.state.value.amount_basis.value == "mole_fraction"
        else:
            assert "TiO1.5" in (composition.state.reason or "")
            assert "unsupported component" in (composition.state.reason or "")


def test_production_fidelity_checker_rejects_a_mutated_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    original_resolver = validator.resolve_fidelity_sample

    def mutated_resolver(doc: dict, sample: dict):
        value = original_resolver(doc, sample)
        if sample.get("path", "").endswith(".values.gamma"):
            value = "-999"
        return value

    monkeypatch.setattr(validator, "resolve_fidelity_sample", mutated_resolver)
    errors = validator.check_all_fidelity_samples_match(document, label=SOURCE_ID)
    assert errors
    assert any("mismatch" in error for error in errors)
