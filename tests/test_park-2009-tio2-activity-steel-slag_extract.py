from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from simulator.battery.enums import Quantity, ValueKind
from simulator.battery.migrate import Migrator
from tools import validate_literature_extracts as validator


ROOT = Path(__file__).resolve().parents[1]
SOURCE_ID = "park-2009-tio2-activity-steel-slag"
EXTRACT = ROOT / "data/literature/extracts" / f"{SOURCE_ID}.yaml"
SLAG_COMPONENTS = {"CaO", "Al2O3", "SiO2", "TiO2", "CaF2", "MgO"}


def test_table1_and_figure6_pins_keep_full_caf2_composition_and_unknown_basis() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    observations = document["species"]["TiO2"]["observations"]
    assert len(observations) == 12
    assert {row["values"]["formula"] for row in observations} == {"TiO2"}

    first = observations[0]
    last = observations[-1]
    assert first["observation_id"] == "park2009_fig6_10m_0_gamma_tio2"
    assert first["values"]["log10_gamma_as_digitized"] == "0.10"
    assert first["values"]["gamma"] == "1.25893"
    assert first["point_conditions"]["composition"]["state"]["value"]["components"] == {
        "CaO": "42.6", "Al2O3": "6.1", "SiO2": "19.5", "TiO2": "14.7", "CaF2": "6.7", "MgO": "10.4"
    }
    assert last["observation_id"] == "park2009_fig6_18m_5a_gamma_tio2"
    assert last["point_conditions"]["composition"]["state"]["value"]["components"]["TiO2"] == "4.5"
    assert last["point_conditions"]["composition"]["state"]["value"]["components"]["CaF2"] == "3.6"

    for row in observations:
        assert row["phase"] == "unknown"
        locator = row["locator"]
        assert locator["page"] == 5
        assert locator["published_page"] == 341
        assert locator["figure"] == "6"
        assert locator["row"] and locator["column"]
        assert locator["line_range"] == "295-297"
        assert row["point_conditions"]["temperature_K"]["state"]["value"] == "1873"
        assert row["point_conditions"]["temperature_K"]["as_printed"] == "1873 K"
        composition = row["point_conditions"]["composition"]
        assert set(composition["state"]["value"]["components"]) == SLAG_COMPONENTS
        assert composition["state"]["value"]["amount_basis"] == "mass_percent"
        assert composition["locator"]["table"] == "1"
        assert composition["locator"]["row"]
        assert row["standard_state"]["state"] == {"tag": "unknown", "reason": "not_stated"}
        assert row["standard_state"]["inferred"] is False
        assert row["titanium_valence_treatment"]["state"] == {
            "tag": "unknown", "reason": "not_reported"
        }
        assert "10^-13 atm" in row["oxygen_potential_basis"]["state"]["value"]
        assert "[Si]" in row["oxygen_potential_basis"]["state"]["value"]
        assert "[Al]" in row["oxygen_potential_basis"]["state"]["value"]
        assert "Fe–11mass%Cr" in row["metal_phase_as_published"]["state"]["value"]
        assert row["values"]["source_tag"] == "figure_digitized"
        assert row["values"]["status"] == "estimated"

    contexts = {
        int(row["locator"]["figure"]): row
        for row in document["species"]["TiO2"]["context"]
    }
    assert set(contexts) == {4, 5, 6}
    expected_counts = {4: (12, 8, 4), 5: (12, 9, 3), 6: (12, 12, 0)}
    for figure, (point_count, unique_count, ambiguous_count) in expected_counts.items():
        context = contexts[figure]
        values = context["values"]
        points = values["points"]
        assert len(points) == point_count
        assert values["source_tag"] == "figure_digitized"
        assert values["status"] == "estimated"
        assert len(values["axis_calibration"]["x"]["calibration"]) >= 2
        assert len(values["axis_calibration"]["y"]["calibration"]) >= 2
        assert sum(point["association"]["status"] == "uniquely_associated" for point in points) == unique_count
        ambiguous = [point for point in points if point["association"]["status"] == "association_ambiguous"]
        assert len(ambiguous) == ambiguous_count
        assert all(point["association"]["reason"] == "association_ambiguous" for point in ambiguous)
        assert all(point["plotted_x_composition_variable"] for point in ambiguous)
        assert all(point["locator"]["figure"] == str(figure) for point in points)
        assert all(set(point["pixel_coordinates"]) == {"x", "y"} for point in points)
        assert all(point["read_values"] for point in points)

    assert len(document["fidelity_samples"]) == 356
    assert validator.check_all_fidelity_samples_match(document, label=SOURCE_ID) == []
    warnings = validator.fidelity_source_warnings(document, label=SOURCE_ID)
    assert not [warning for warning in warnings if warning.kind == "uncovered_observation"]


def test_isolated_migration_preserves_figure_value_temperature_and_source_composition(tmp_path: Path) -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    copied_extract = tmp_path / EXTRACT.name
    copied_extract.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    migrator = Migrator(root=ROOT, index=None, aliases={})
    migrator._migrate_extract(copied_extract)
    migrator.finalize()
    migrated = [row for row in migrator.result.observations.values() if row.source_id == SOURCE_ID]

    assert len(migrated) == 12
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
        source_observation_id = row.observation_id.removeprefix(f"{SOURCE_ID}::")
        source_row = next(
            item
            for item in document["species"]["TiO2"]["observations"]
            if item["observation_id"] == source_observation_id
        )
        expected_log_gamma = Decimal(source_row["values"]["log10_gamma_as_digitized"])
        expected_gamma = Decimal("10") ** expected_log_gamma
        assert abs(row.value.point - expected_gamma) < Decimal("0.00001")
        assert row.identity.reference_state.is_unknown
        if composition.state.is_value:
            assert composition.state.value.amount_basis.value == "mole_fraction"
            assert "CaF2" in {formula for formula, _ in composition.state.value.components}
        else:
            assert composition.state.reason
            assert "CaF2" in source_row["point_conditions"]["composition"]["state"]["value"]["components"]


def test_production_fidelity_checker_rejects_a_mutated_figure_read(monkeypatch: pytest.MonkeyPatch) -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    original_resolver = validator.resolve_fidelity_sample

    def mutated_resolver(doc: dict, sample: dict):
        value = original_resolver(doc, sample)
        if sample.get("path", "").endswith(".values.points[0].read_values.log10_gamma_as_digitized"):
            return "-999"
        return value

    monkeypatch.setattr(validator, "resolve_fidelity_sample", mutated_resolver)
    errors = validator.check_all_fidelity_samples_match(document, label=SOURCE_ID)
    assert errors
    assert any("mismatch" in error for error in errors)
