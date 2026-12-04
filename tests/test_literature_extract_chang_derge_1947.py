"""Chang and Derge 1947 Table 14: printed relative silica activities."""

from decimal import Decimal
from pathlib import Path

import pytest

from simulator.battery import migrate
from simulator.battery.enums import Quantity, Rail
from simulator.battery.score import rail_for_quantity, temperature_of


ROOT = Path(__file__).resolve().parents[1]
SOURCE_ID = "chang-derge-1947-trans-aime-172-90-cao-sio2-emf"
EXTRACT = ROOT / "data/literature/extracts" / f"{SOURCE_ID}.yaml"
ANCHOR = "chang_derge_1947_t14_0045_1575"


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


def test_chang_derge_1947_table_14_and_excluded_figure():
    document = migrate.load_yaml(EXTRACT)
    silica = document["species"]["SiO2"]
    printed = {row["observation_id"]: row for row in silica["observations"]}
    assert len(printed) == 20
    anchor = printed[ANCHOR]
    assert anchor["locator"]["page"] == 25
    assert anchor["locator"]["published_page"] == 114
    assert anchor["locator"]["table"] == "14"
    assert anchor["locator"]["row"] == "0045"
    assert anchor["values"]["activity"] == "0.518", ANCHOR
    assert anchor["values"]["composition_wt_pct"] == {"CaO": "45.0", "SiO2": "55.0"}
    polymorph = anchor["standard_state"]["endmember"]["polymorph"]
    assert polymorph["value"] == "cristobalite_high"
    assert "1600" in anchor["standard_state_as_printed"]
    context = {row["observation_id"]: row for row in silica["context"]}
    assert context["chang_derge_1947_fig28_excluded"]["values"]["digitisation"] == (
        "excluded"
    )
    assert "chang_derge_1947_t14_beta_cristobalite_1600" in context
    assert context["chang_derge_1947_t14_beta_cristobalite_1600"]["values"][
        "activity_as_printed"
    ] == "1.000"

    rows = _migrated()
    assert len(rows) == 20
    assert "chang_derge_1947_fig28_excluded" not in rows
    migrated = rows[ANCHOR]
    assert migrated.locator.page == 25
    assert migrated.locator.published_page == 114
    assert migrated.value.point == Decimal("0.518")
    assert migrated.identity.quantity.value is Quantity.ACTIVITY
    assert migrated.identity.species.phase.value.value == "l"
    assert (
        rail_for_quantity(Quantity.ACTIVITY, species_formula="SiO2")
        is Rail.MELT_ACTIVITY
    )
    assert temperature_of(migrated.identity) == Decimal("1848.15")


def test_chang_derge_1947_pin_rejects_mutated_activity(monkeypatch):
    original = migrate.load_yaml

    def wrong_activity(path):
        document = original(path)
        if path == EXTRACT:
            anchor = next(
                row
                for row in document["species"]["SiO2"]["observations"]
                if row["observation_id"] == ANCHOR
            )
            anchor["values"]["activity"] = "0.519"
        return document

    monkeypatch.setattr(migrate, "load_yaml", wrong_activity)
    with pytest.raises(AssertionError, match=ANCHOR):
        test_chang_derge_1947_table_14_and_excluded_figure()
