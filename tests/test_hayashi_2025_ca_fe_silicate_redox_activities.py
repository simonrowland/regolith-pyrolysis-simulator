from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from simulator.battery import migrate
from simulator.battery.migrate import Migrator, to_plain


ROOT = Path(__file__).resolve().parents[1]
SID = "hayashi-2025-ca-fe-silicate-redox-activities"
SLUG = "hayashi_2025_ca_fe_silicate_redox_activities"
EXTRACT = ROOT / "data/literature/extracts" / f"{SID}.yaml"


def _obs_id(row: int, column: int) -> str:
    return f"{SLUG}_p003_t01_r{row:02d}_c{column:02d}"


_TABLE1A_ROWS = (4, 5, 6, 7, 8, 11, 16)
_TABLE1DE_ROWS = range(7, 18)
_TABLE1_SAMPLE_LABELS = {
    "A1", "A2", "A3", "A4", "A5", "B1", "B2", "C1", "C2", "C3",
    "D1", "D2", "E1", "E2",
}
_EXPECTED_OBSERVATION_IDS = (
    {_obs_id(row, column) for row in _TABLE1A_ROWS for column in (3, 4, 5)}
    | {_obs_id(row, column) for row in _TABLE1DE_ROWS for column in (12, 14, 13, 15)}
)


def _load_and_migrate() -> tuple[dict, Migrator, list]:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    migrator = Migrator(ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    observations = [
        row
        for row in migrator.result.observations.values()
        if row.source_id == SID
    ]
    return document, migrator, observations


def test_hayashi_table_1_rows_and_render_pins() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    species = document["species"]
    observations = {
        (formula, row["observation_id"]): row
        for formula, block in species.items()
        for row in block.get("observations", [])
    }
    assert {
        row["values"]["sample_as_published"]
        for row in observations.values()
    } == _TABLE1_SAMPLE_LABELS
    assert {observation_id for _, observation_id in observations} == (
        _EXPECTED_OBSERVATION_IDS
    )

    render_pins = (
        ("Fe", _obs_id(4, 3), "78.3", "1(a)"),
        ("FeO", _obs_id(7, 12), ".101", "1(d)"),
        ("FeO1.5", _obs_id(17, 15), "5.42", "1(e)"),
        ("FeO", _obs_id(16, 12), ".564", "1(d)"),
    )
    for formula, observation_id, value, table in render_pins:
        row = observations[(formula, observation_id)]
        field = "value" if formula == "Fe" else "activity" if table == "1(d)" else "gamma"
        assert row["values"][field] == value
        assert row["locator"]["page"] == 3
        assert row["locator"]["table"] == table

    assert observations[("Fe", _obs_id(4, 3))]["values"]["oxygen_partial_pressure"] == {
        "value": "10^-9",
        "units": "atm",
        "as_printed": "10^-9 atm",
        "locator": observations[("Fe", _obs_id(4, 3))]["values"]["oxygen_partial_pressure"]["locator"],
    }
    e2_composition = observations[("FeO1.5", _obs_id(17, 15))]["values"]["composition_as_published"]["components"]
    assert sum(Decimal(value) for value in e2_composition.values()) == Decimal("100.5")


def test_hayashi_isolated_migration_binds_conditions_and_only_declared_schema_gaps() -> None:
    document, migrator, observations = _load_and_migrate()
    assert migrator.result.validation.hard_issues == ()

    unknown_quantity_ids = {
        row.observation_id.split("::", 1)[1]
        for row in observations
        if row.identity.quantity.is_unknown
    }
    expected_unknown_quantity_ids = {
        _obs_id(table_row, column)
        for table_row in (4, 5, 6, 7, 8, 11, 16)
        for column in (4, 5)
    }
    assert unknown_quantity_ids == expected_unknown_quantity_ids
    assert {
        row.observation_id.split("::", 1)[1]
        for row in observations
        if row.value.kind.value == "unavailable"
    } == expected_unknown_quantity_ids
    unavailable_reasons = {
        row.observation_id.split("::", 1)[1]: row.value.unavailable_reason
        for row in observations
        if row.value.kind.value == "unavailable"
    }
    assert unavailable_reasons == {
        observation_id: (
            "declared quantity is unknown; unsupported quantity 'Fe3plus_oct_over_total_Fe'; refusing to pick a number"
            if observation_id.endswith("_c04")
            else "declared quantity is unknown; unsupported quantity 'Fe3plus_tetr_over_total_Fe'; refusing to pick a number"
        )
        for observation_id in expected_unknown_quantity_ids
    }
    assert all(row.identity.species is not None for row in observations)
    assert all(not row.identity.species.phase.is_unknown for row in observations)

    source_rows = {
        row["observation_id"]: row
        for block in document["species"].values()
        for row in block.get("observations", [])
    }
    migrated_ids = {
        row.observation_id.split("::", 1)[1]
        for row in observations
    }
    assert migrated_ids == _EXPECTED_OBSERVATION_IDS
    for row in source_rows.values():
        conditions = row["point_conditions"]
        published = row["values"]["composition_as_published"]["components"]
        assert conditions["temperature_K"]["state"]["tag"] == "value"
        assert conditions["fO2_Pa"]["state"]["tag"] == "value"
        assert "Fe2O3" not in published
        assert published["FeO1.5"]
        assert conditions["total_pressure_Pa"]["state"]["tag"] == "unknown"

    migrated_by_id = {
        row.observation_id.split("::", 1)[1]: row for row in observations
    }
    assert set(migrated_by_id) == set(source_rows)
    for local_id, row in migrated_by_id.items():
        uptake = [n for n in row.notices if "Fe uptake by Pt" in n.reason]
        assert len(uptake) == int(local_id.endswith(("_c12", "_c13", "_c14", "_c15")))
        for notice in uptake:
            assert notice.affected_quantities == (row.identity.quantity.value,)
            assert "5.87" in notice.reason and "8.98" in notice.reason
            assert "p. 3" in notice.origin and "p. 8" in notice.origin
        conditions = row.point_conditions
        assert conditions["temperature_K"].state.value == Decimal("1573")
        assert conditions["fO2_Pa"].state.is_value
        assert row.identity.temperature_K.value == Decimal("1573")
        assert row.identity.fO2_Pa.is_value
        if not local_id.endswith(("_c12", "_c14")):
            assert conditions["composition"].state.is_unknown
            assert row.identity.composition.is_unknown
            continue
        published = source_rows[local_id]["values"]["composition_as_published"]["components"]
        assert row.identity.composition.is_value
        amounts = row.identity.composition.value.as_map()
        assert set(amounts) == {"FeO", "Fe2O3", "CaO", "SiO2"}
        assert sum(amounts.values()) == pytest.approx(Decimal(1))
        # Compare atom ratios to the printed Si inventory, independent of closure.
        for oxide, printed, atoms in (
            ("FeO", "FeO", 1), ("Fe2O3", "FeO1.5", 2), ("CaO", "CaO", 1)
        ):
            assert atoms * amounts[oxide] / amounts["SiO2"] == pytest.approx(
                Decimal(published[printed]) / Decimal(published["SiO2"])
            ), f"atom ratio {local_id} {oxide}"
    for observation_id in (_obs_id(4, 3), _obs_id(7, 12), _obs_id(17, 15)):
        assert migrated_by_id[observation_id].identity.total_pressure_Pa.is_unknown

    fe2 = migrated_by_id[_obs_id(4, 3)]
    a_feo = migrated_by_id[_obs_id(7, 12)]
    gamma_feo = migrated_by_id[_obs_id(7, 14)]
    gamma_plain = to_plain(gamma_feo)
    assert to_plain(fe2)["value"]["point"] == "0.783"
    assert to_plain(a_feo)["value"]["point"] == "0.101"
    assert to_plain(gamma_feo)["value"]["point"] == "0.388"
    assert fe2.identity.fO2_Pa.value == Decimal("0.000101325")
    assert migrated_by_id[_obs_id(17, 15)].identity.fO2_Pa.value == Decimal("10.1325")

    contexts = {
        row["context_id"]
        for rows in migrator.result.context_by_work.values()
        for row in rows
    }
    assert a_feo.derived_from == (f"{SID}::context::{SLUG}_table1c_A4_cfe_pt",)
    assert gamma_plain["derived_from"] == [
        f"{SID}::{_obs_id(7, 12)}",
        f"{SID}::context::{SLUG}_table1b_A4_composition",
    ]
    assert a_feo.derived_from[0] in contexts
    assert gamma_plain["derived_from"][1] in contexts


def test_hayashi_reviewed_evidence_classes_and_experiment_locator() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    assert document["review_status"] == "draft"

    fe_observations = document["species"]["Fe"]["observations"]
    assert {row["observation_id"] for row in fe_observations} == {
        _obs_id(table_row, column)
        for table_row in _TABLE1A_ROWS
        for column in (3, 4, 5)
    }
    assert all(
        row["values"]["method_class"] == "measured_reduced"
        and row["values"]["evidence_class"] == "measured_reduced"
        for row in fe_observations
    )
    a1_fe2 = next(row for row in fe_observations if row["observation_id"] == _obs_id(4, 3))
    assert a1_fe2["values"]["method_class"] == "measured_reduced"
    assert a1_fe2["values"]["evidence_class"] == "measured_reduced"
    assert a1_fe2["values"]["attribution"] == "Present authors, Table 1(a); Figure 1 spectra are not digitized."
    assert a1_fe2["values"]["derivation"]["raw_inputs"]["locator"] == {
        "page": 3,
        "pdf_page_index": 2,
        "published_page": "2400068 (3 of 8)",
        "figure": "1",
        "note": "Figure 1 presents spectra; numerical subspectral absorption areas are not tabulated.",
    }

    all_contexts = [
        row
        for block in document["species"].values()
        for row in block.get("context", [])
    ]
    cfe_rows = [row for row in all_contexts if "table1c_" in row["observation_id"]]
    expected_cfe_ids = {
        f"{SLUG}_table1c_{sample}_cfe_pt"
        for sample in ("A4", "A5", "B1", "B2", "C1", "C2", "C3", "D1", "D2", "E1", "E2")
    }
    assert {row["observation_id"] for row in cfe_rows} == expected_cfe_ids
    assert {row["values"]["method_class"] for row in cfe_rows} == {"measured_reduced"}

    compositions = {
        row["values"]["sample_as_published"]: row
        for row in all_contexts
        if row["observation_id"].endswith("_composition")
    }
    for sample in ("B1", "B2", "C2", "C3", "D1", "D2", "E2"):
        assert compositions[sample]["values"]["method_class"] == "model_derived"
        assert "Equations (1)-(3)" in compositions[sample]["values"]["derivation_as_printed"]
    for sample in ("A4", "A5", "C1", "E1"):
        assert compositions[sample]["values"]["method_class"] == "measured_direct"

    experiment = document["experiments"][0]
    assert experiment["locator"] == {
        "page": 8,
        "pdf_page_index": 7,
        "published_page": "2400068 (8 of 8)",
        "section": "Equilibrium Experiments",
    }
    a1_duration = a1_fe2["point_conditions"]["equilibration_time_h"]
    assert a1_duration["locator"]["page"] == 2

    gamma_sample = document["fidelity_samples"][2]
    assert gamma_sample["locator"] == {
        "page": 3,
        "pdf_page_index": 2,
        "published_page": "2400068 (3 of 8)",
        "table": "1(e)",
        "row": "E2",
        "column": "gammaFeO1.5",
    }


def test_hayashi_requires_single_cation_conversion(monkeypatch) -> None:
    resolve = migrate._kume_formula_unit_oxide

    def without_halving(name, **kwargs):
        return ("Fe2O3", Decimal(1)) if name == "FeO1.5" else resolve(name, **kwargs)

    monkeypatch.setattr(migrate, "_kume_formula_unit_oxide", without_halving)
    with pytest.raises(AssertionError, match="atom ratio .* Fe2O3"):
        test_hayashi_isolated_migration_binds_conditions_and_only_declared_schema_gaps()
