from __future__ import annotations

from pathlib import Path

import yaml

from simulator.battery.migrate import torr_to_pa
from tests.battery import factories


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/powell-1971-alkali-sulfate-metasilicate-vapour.yaml"


def test_powell_1971_vapour_rows_and_schema_gap_set() -> None:
    extract = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    migrator = factories.migrate_one_extract(
        ROOT,
        EXTRACT,
        index={EXTRACT.stem: {**extract["source"], "source_id": EXTRACT.stem}},
        aliases={},
    )
    migrator.finalize()
    observations = migrator.result.observations
    assert len(observations) == 290
    assert len(migrator.result.queue) == 292
    assert not [
        issue
        for issue in migrator.result.validation.issues
        if issue.reason.value == "conditional_field"
    ]

    for family in extract["species"].values():
        for row in family["observations"]:
            values = row["values"]
            conditions = values["point_conditions"]
            if "T_K" in values:
                condition = conditions["temperature_K"]
            elif "T_C" in values:
                condition = conditions["T_C"]
            else:
                assert row["observation_id"].endswith("slope_enthalpy")
                condition = conditions["temperature_K"]
            assert condition["state"]["tag"] in {"value", "unknown"}
            assert condition["locator"]["page"] == row["locator"]["page"]

    quantity_unknown = {
        observation.observation_id
        for observation in observations.values()
        if observation.identity.quantity.is_unknown
    }
    expected_unknown = {
        f"{EXTRACT.stem}::{row['observation_id']}"
        for family in extract["species"].values()
        for row in family["observations"]
        if row["values"]["quantity"] in {
            "torsion_effusion_total_pressure",
            "vaporisation_enthalpy_per_mole_gas_unresolved_reaction",
            "quoted_salt_vapour_pressure_unresolved_gas_species",
            "positive_equilibrium_constant_and_dissociation_degree",
        }
    }
    assert quantity_unknown == expected_unknown
    assert len(quantity_unknown) == 50
    apparent = [
        row for row in observations.values()
        if row.observation_id.endswith("_apparent_knudsen_pressure")
    ]
    assert len(apparent) == 117
    for row in apparent:
        assert row.identity.quantity.value == "p_partial"
        assert row.identity.species.phase.value == "g"
        assert row.value.point is not None and row.identity.temperature_K.is_value
        assert any(
            n.stated_default and "Apparent Knudsen" in n.reason
            and n.stated_default.assumed_value == f"{row.identity.species.formula}(g)"
            for n in row.notices
        )
    first = observations[f"{EXTRACT.stem}::powell_1971_t01_r02_apparent_knudsen_pressure"]
    assert first.value.point == torr_to_pa("7.37e-4")
    species_absent = {
        observation_id
        for observation_id, observation in observations.items()
        if observation.identity.species is None
    }
    assert species_absent == {
        f"{EXTRACT.stem}::powell_1971_eyber_na2so4_r0{row}_log_kp"
        for row in range(1, 7)
    }
    phase_unknown = {
        observation_id
        for observation_id, observation in observations.items()
        if observation.identity.species is not None
        and observation.identity.species.phase.is_unknown
    }
    assert phase_unknown == {
        f"{EXTRACT.stem}::{observation_id}"
        for observation_id in (
            "powell_1971_t01_r05_mass_loss_rate",
            "powell_1971_t01_r13_mass_loss_rate",
            "powell_1971_p101_r04_dissociation_and_kp",
            "powell_1971_p101_r05_dissociation_and_kp",
        )
    }
    assert all(
        not observation.identity.species.phase.is_unknown
        for observation_id, observation in observations.items()
        if observation.identity.species is not None and observation_id not in phase_unknown
    )

    # Render pins: PDF pages 79, 81, and 45. Values remain in their printed units/forms.
    rows = {
        row["observation_id"]: row
        for family in extract["species"].values()
        for row in family["observations"]
    }
    assert "simulator/battery/enums.py::Quantity.P_SAT" in rows[
        "powell_1971_t01_r05_apparent_knudsen_pressure"
    ]["values"]["schema_gap_note"]
    assert "simulator/battery/migrate.py::_pressure_species_phase_provenance" in rows[
        "powell_1971_t01_r05_apparent_knudsen_pressure"
    ]["values"]["schema_gap_note"]
    positive_k_note = rows["powell_1971_p101_r04_dissociation_and_kp"]["values"][
        "schema_gap_note"
    ]
    assert "simulator/battery/enums.py::Quantity.LOG10_K_REACTION" in positive_k_note
    assert "tools/validate_literature_extracts.py::OBSERVATION_TYPES" in positive_k_note
    assert "simulator/battery/migrate.py::TYPE_QUANTITY" in positive_k_note
    assert (
        rows["powell_1971_t01_r02_mass_loss_rate"]["values"]["mass_loss_rate_as_printed"]
        == "3.33 x 10-3"
    )
    assert rows["powell_1971_t01_r02_mass_loss_rate"]["locator"] == {"page": 79, "table": "1", "row": "2"}
    assert (
        rows["powell_1971_t01_r02_apparent_knudsen_pressure"]["values"][
            "apparent_pressure_as_printed"
        ]
        == "7.37 x 10-4"
    )
    assert (
        rows["powell_1971_t02_r19_apparent_knudsen_pressure"]["values"][
            "apparent_pressure_as_printed"
        ]
        == "4.90 x 10-3"
    )
    assert (
        rows["powell_1971_eyber_na2so4_r05_pressure"]["values"][
            "quoted_pressure_as_printed"
        ]
        == "0.80"
    )
    t09_1036 = rows["powell_1971_t09_r05_apparent_knudsen_pressure"]
    assert t09_1036["values"]["apparent_pressure_torr"] == 0.00849
    assert t09_1036["values"]["apparent_pressure_as_printed"] == "8.49 x 10-3"
    assert t09_1036["locator"] == {"page": 116, "table": "9", "row": "5"}

    eyber_log_rows = [
        rows[f"powell_1971_eyber_na2so4_r{row:02d}_log_kp"]
        for row in range(1, 7)
    ]
    assert all("reaction" not in row["values"] for row in eyber_log_rows)

    liquid_ids = {
        *(f"powell_1971_eyber_na2so4_r{row:02d}_pressure" for row in range(1, 6)),
        *(f"powell_1971_eyber_na2so4_r{row:02d}_log_kp" for row in range(1, 7)),
        "powell_1971_p100_r01_dissociation_and_kp",
        "powell_1971_p100_r02_dissociation_and_kp",
        "powell_1971_t06_r01_slope_enthalpy",
        "powell_1971_t06_r03_slope_enthalpy",
        *(f"powell_1971_p101_r{row:02d}_dissociation_and_kp" for row in range(1, 4)),
    }
    assert all(rows[observation_id]["phase"] == "l" for observation_id in liquid_ids)
    assert all(
        observations[f"{EXTRACT.stem}::{observation_id}"].identity.species.phase.value == "l"
        for observation_id in liquid_ids
        if observations[f"{EXTRACT.stem}::{observation_id}"].identity.species is not None
    )
    assert all(rows[observation_id].get("phase") is None for observation_id in {
        "powell_1971_t01_r05_mass_loss_rate",
        "powell_1971_t01_r05_apparent_knudsen_pressure",
        "powell_1971_t01_r13_mass_loss_rate",
        "powell_1971_t01_r13_apparent_knudsen_pressure",
        "powell_1971_p101_r04_dissociation_and_kp",
        "powell_1971_p101_r05_dissociation_and_kp",
    })

    janaf_ids = {
        *(f"powell_1971_p100_r{row:02d}_dissociation_and_kp" for row in range(1, 6)),
        *(f"powell_1971_p101_r{row:02d}_dissociation_and_kp" for row in range(1, 6)),
    }
    assert all(
        rows[observation_id]["values"]["evidence_class"] == "measured_reduced"
        and rows[observation_id]["values"]["method_class"] == "measured_reduced"
        and "JANAF" in rows[observation_id]["values"]["derivation"]["relation"]
        and observations[f"{EXTRACT.stem}::{observation_id}"].evidence.class_.value == "measured_reduced"
        for observation_id in janaf_ids
    )

    assert {
        observation_id
        for observation_id, observation in observations.items()
        if observation.identity.temperature_K is None
    } == {
        f"{EXTRACT.stem}::powell_1971_t06_r{row:02d}_slope_enthalpy"
        for row in range(1, 8)
    }  # Table 6 has high/low fit segments but no numeric temperature bounds.
    assert all(
        observation.identity.total_pressure_Pa is None
        or observation.identity.total_pressure_Pa.tag.value != "value"
        for observation in observations.values()
    )
