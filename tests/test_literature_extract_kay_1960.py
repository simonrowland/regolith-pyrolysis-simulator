"""Kay 1960 silica-activity tables: printed rows, locators, and one bad digit."""

from decimal import Decimal
from pathlib import Path

import pytest

from simulator.battery import migrate
from simulator.battery.enums import Quantity, Rail
from simulator.battery.score import rail_for_quantity, temperature_of


ROOT = Path(__file__).resolve().parents[1]
SOURCE_ID = "kay-1960-silica-slag-systems-thesis"
EXTRACT = ROOT / "data/literature/extracts" / f"{SOURCE_ID}.yaml"
ANCHOR = "kay_1960_t3_p44_r34_t1451"


def _migrated():
    reader = migrate.Migrator(root=ROOT, index={}, aliases={})
    reader._migrate_extract(EXTRACT)
    reader.finalize()
    result = reader.result
    assert not result.validation.hard_issues, result.validation.hard_issues
    return {
        row.observation_id.split("::")[-1]: row
        for row in result.observations.values()
    }


def test_kay_1960_activity_rows_and_reference_state():
    document = migrate.load_yaml(EXTRACT)
    silica = document["species"]["SiO2"]["observations"]
    assert len(silica) == 162
    printed = {row["observation_id"]: row for row in silica}
    anchor = printed[ANCHOR]
    assert anchor["locator"]["page"] == 44
    assert anchor["locator"]["table"] == "3"
    assert anchor["locator"]["row"] == "34"
    assert anchor["values"]["activity"] == "0.967", ANCHOR
    assert anchor["values"]["composition_wt_pct"] == {
        "CaO": "38.1",
        "Al2O3": "0.6",
        "SiO2": "61.3",
    }
    assert anchor["standard_state"]["endmember"]["phase"]["value"] == "cr"
    assert anchor["standard_state"]["endmember"]["polymorph"]["tag"] == "unknown"
    assert "cristobalite" in anchor["standard_state_as_printed"]
    hot = printed["kay_1960_t3_p46_r34_t1548"]
    assert hot["locator"]["page"] == 46
    assert hot["values"]["activity"] == "0.762"
    odd = printed["kay_1960_t3_p45_r15_t1503"]
    assert odd["values"]["composition_wt_pct"]["SiO2"] == "48.4"
    assert "91.0" in odd["locator"]["note"]

    rows = _migrated()
    assert len(rows) == 162
    migrated = rows[ANCHOR]
    assert migrated.locator.page == 44
    assert migrated.value.point == Decimal("0.967")
    assert migrated.identity.quantity.value is Quantity.ACTIVITY
    assert migrated.identity.species.phase.value.value == "l"
    assert (
        rail_for_quantity(Quantity.ACTIVITY, species_formula="SiO2")
        is Rail.MELT_ACTIVITY
    )
    assert temperature_of(migrated.identity) == Decimal("1724.15")
    assert rows["kay_1960_t3_p46_r34_t1548"].value.point == Decimal("0.762")
    assert temperature_of(rows["kay_1960_t3_p46_r34_t1548"].identity) == Decimal(
        "1821.15"
    )


def test_kay_1960_pin_rejects_mutated_activity(monkeypatch):
    original = migrate.load_yaml

    def wrong_activity(path):
        document = original(path)
        if path == EXTRACT:
            anchor = next(
                row
                for row in document["species"]["SiO2"]["observations"]
                if row["observation_id"] == ANCHOR
            )
            anchor["values"]["activity"] = "0.968"
        return document

    monkeypatch.setattr(migrate, "load_yaml", wrong_activity)
    with pytest.raises(AssertionError, match=ANCHOR):
        test_kay_1960_activity_rows_and_reference_state()
