from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from simulator.battery.enums import Quantity, ValueKind
from simulator.battery.migrate import Migrator
from tools import validate_literature_extracts as validator


ROOT = Path(__file__).resolve().parents[1]
SOURCE_ID = "jung-fruehan-2001-isij-tiox-ladle-slags"
EXTRACT = ROOT / "data/literature/extracts" / f"{SOURCE_ID}.yaml"
SLAG_COMPONENTS = {"CaO", "SiO2", "Al2O3", "MgO", "TiO1.5", "TiO2"}
TABLE_TRANSCRIPTION = f"tables/{SOURCE_ID}/table2-3-printed-cell-transcription.txt"
TABLE_TRANSCRIPTION_SHA256 = "0cf2a39e69be8a77a6fa37cea9e28350e5ab530f6d7457e951f225d804f72ed0"
TEXT_SOURCE = (
    "text/jung-fruehan-2001-isij-tiox-ladle-slags/mineru/p001-p007/out/"
    "src--jung-fruehan-2001-isij-tiox-ladle-slags--JungFruehan2001_ISIJInt41_1447-p001-p007/"
    "vlm/src--jung-fruehan-2001-isij-tiox-ladle-slags--JungFruehan2001_ISIJInt41_1447-p001-p007.md"
)
TEXT_SOURCE_SHA256 = "1a79efa6ff8b88e9bb3fd3831dbe9f705f11049da3ad7a338d496563931b4c02"


def _observations(document: dict) -> list[tuple[str, dict]]:
    return [
        (formula, row)
        for formula, block in document["species"].items()
        for row in block["observations"]
    ]


def test_rendered_table_pins_standard_state_and_fidelity_coverage() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    rows = _observations(document)
    assert len(rows) == 38
    assert {formula: sum(candidate == formula for candidate, _ in rows) for formula in document["species"]} == {
        "TiO1_5": 19,
        "TiO2": 19,
    }
    assert sum(row["locator"]["table"] == "2" for _, row in rows) == 24
    assert sum(row["locator"]["table"] == "3" for _, row in rows) == 14

    first = next(row for _, row in rows if row["observation_id"] == "jung2001_table2_row_01_gamma_tio1_5")
    last = next(row for _, row in rows if row["observation_id"] == "jung2001_table3_row_07_gamma_tio2")
    assert first["values"]["gamma"] == "0.39"
    assert first["point_conditions"]["composition"]["state"]["value"]["components"]["CaO"] == "49.42"
    assert last["values"]["gamma"] == "0.63"
    assert last["point_conditions"]["composition"]["state"]["value"]["components"]["TiO2"] == "6.47"

    for _, row in rows:
        assert row["locator"]["page"] == 3
        assert row["locator"]["published_page"] == 1449
        assert row["locator"]["table"] in {"2", "3"}
        assert row["locator"].get("row") and row["locator"].get("column")
        assert row["locator"].get("line_range")
        comp = row["point_conditions"]["composition"]["state"]["value"]
        assert set(comp["components"]) == SLAG_COMPONENTS
        assert comp["amount_basis"] == "mass_percent"
        assert row["point_conditions"]["temperature_K"]["state"]["value"] == "1873"
        assert row["point_conditions"]["temperature_K"]["as_printed"] == (
            "1873 K" if row["locator"]["table"] == "2" else "1 873 K"
        )
        standard_state = row["standard_state"]
        assert standard_state["as_printed"].endswith("pure solid state.")
        assert standard_state["state"]["tag"] == "value"
        assert standard_state["state"]["value"]["endmember"]["phase"]["value"] == "cr"
        assert row["titanium_oxide_basis"]["state"]["tag"] == "value"
        treatment = row["titanium_valence_treatment"]["state"]["value"]
        assert "Ti3+" in treatment and "Ti4+" in treatment and "TiO" in treatment and "Ti3O5" in treatment
        assert "Ti2+" not in treatment
        assert "C/CO" in row["oxygen_potential_basis"]["state"]["value"]
        assert "Fe" in row["metal_phase_as_published"]["state"]["value"]
        assert row["metal_composition_as_published"]["state"]["value"]["components"]
        metal_locator = row["metal_composition_as_published"]["locator"]
        assert metal_locator["source_path"] == TABLE_TRANSCRIPTION
        assert metal_locator["source_sha256"] == TABLE_TRANSCRIPTION_SHA256

    samples = document["fidelity_samples"]
    assert len(samples) == 228
    assert not any(".metal_composition_as_published." in sample["path"] for sample in samples)
    source_digests = {
        (sample["locator"]["source_path"], sample["locator"]["source_sha256"])
        for sample in samples
    }
    assert source_digests == {
        (TABLE_TRANSCRIPTION, TABLE_TRANSCRIPTION_SHA256),
        (TEXT_SOURCE, TEXT_SOURCE_SHA256),
    }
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

    assert len(migrated) == 38
    for row in migrated:
        assert row.identity.quantity.is_value
        assert row.identity.quantity.value is Quantity.ACTIVITY_COEFFICIENT
        assert row.value.kind is ValueKind.POINT
        assert row.identity.temperature_K.is_value
        assert row.identity.temperature_K.value == Decimal("1873")
        temperature = row.point_conditions["temperature_K"]
        assert temperature.locator is not None
        assert temperature.state.is_value
        assert getattr(temperature.state.value, "point", temperature.state.value) == Decimal("1873")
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
