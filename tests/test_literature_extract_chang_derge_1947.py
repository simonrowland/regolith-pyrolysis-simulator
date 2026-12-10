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
# Printed pure beta-cristobalite row, relative to 1600 C, at each off-1600 column.
_PURE_AT_T = {
    "1575": Decimal("0.920"),
    "1550": Decimal("0.844"),
    "1525": Decimal("0.770"),
    "1500": Decimal("0.702"),
}
_SIGMA_BY_T = {
    "1600": Decimal("0.0248"),
    "1575": Decimal("0.0355"),
    "1550": Decimal("0.0360"),
    "1525": Decimal("0.0365"),
    "1500": Decimal("0.0370"),
}


def _temperature(observation_id: str) -> str:
    return observation_id.rsplit("_", 1)[-1]


def _slag_rows(printed: dict) -> dict:
    return {
        observation_id: row
        for observation_id, row in printed.items()
        if "pure_divisor" not in observation_id
    }


def _derived_activity(printed: str, temperature: str) -> Decimal:
    return Decimal(printed) / _PURE_AT_T[temperature]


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
    slag = _slag_rows(printed)
    assert len(slag) == 20
    assert len(printed) == 24
    anchor = printed[ANCHOR]
    assert anchor["locator"]["page"] == 25
    assert anchor["locator"]["published_page"] == 114
    assert anchor["locator"]["table"] == "14"
    assert anchor["locator"]["row"] == "0045"
    assert anchor["values"]["activity_as_printed"] == "0.518", ANCHOR
    expected = _derived_activity("0.518", "1575")
    assert Decimal(anchor["values"]["activity"]) == expected, ANCHOR
    assert anchor["values"]["activity"] != anchor["values"]["activity_as_printed"]
    assert anchor["values"]["method_class"] == "measured_reduced", ANCHOR
    assert anchor["values"]["admission_status"] == "admitted", ANCHOR
    assert anchor["derived_from"] == ["chang_derge_1947_t14_pure_divisor_1575"]
    assert "1600" in anchor["derivation"]["note"]
    assert "0.702" in anchor["derivation"]["note"]
    assert anchor["values"]["composition_wt_pct"] == {"CaO": "45.0", "SiO2": "55.0"}
    polymorph = anchor["standard_state"]["endmember"]["polymorph"]
    assert polymorph["value"] == "cristobalite_high"
    assert "1600" in anchor["standard_state_as_printed"]
    for observation_id, row in slag.items():
        temperature = _temperature(observation_id)
        values = row["values"]
        if temperature == "1600":
            assert "flag" not in values, observation_id
            assert values["method_class"] == "measured_direct", observation_id
            assert values["activity"] == values["activity_as_printed"], observation_id
            assert values["admission_status"] == "admitted", observation_id
            continue
        assert values["flag"] == "activity_reference_temperature_assumed", observation_id
        assert values["admission_status"] == "admitted", observation_id
        assert values["method_class"] == "measured_reduced", observation_id
        assert Decimal(values["activity"]) == _derived_activity(
            values["activity_as_printed"], temperature
        ), observation_id
        assert values["activity"] != values["activity_as_printed"], observation_id
    context = {row["observation_id"]: row for row in silica["context"]}
    assert context["chang_derge_1947_fig28_excluded"]["values"]["digitisation"] == (
        "excluded"
    )
    assert "chang_derge_1947_t14_beta_cristobalite_1600" in context
    assert context["chang_derge_1947_t14_beta_cristobalite_1600"]["values"][
        "activity_as_printed"
    ] == "1.000"

    rows = _migrated()
    assert len(_slag_rows(rows)) == 20
    assert "chang_derge_1947_fig28_excluded" not in rows
    migrated = rows[ANCHOR]
    assert any(
        notice.reason
        == "source_flagged_less_reliable: flag=activity_reference_temperature_assumed"
        for notice in migrated.notices
    )
    assert migrated.locator.page == 25
    assert migrated.locator.published_page == 114
    assert migrated.value.point == expected, ANCHOR
    assert migrated.value.point != Decimal("0.518")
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


def test_chang_derge_off_1600_rejects_admitted_raw_printed(monkeypatch):
    original = migrate.load_yaml

    def admit_raw_printed(path):
        document = original(path)
        if path == EXTRACT:
            anchor = next(
                row
                for row in document["species"]["SiO2"]["observations"]
                if row["observation_id"] == ANCHOR
            )
            anchor["values"]["activity"] = anchor["values"]["activity_as_printed"]
            anchor["values"]["method_class"] = "measured_direct"
        return document

    monkeypatch.setattr(migrate, "load_yaml", admit_raw_printed)
    with pytest.raises(AssertionError, match=ANCHOR):
        test_chang_derge_1947_table_14_and_excluded_figure()


def test_chang_derge_migrated_uncertainty_sigma_pin():
    rows = _migrated()
    slag = _slag_rows(rows)
    assert len(slag) == 20
    for observation_id, row in slag.items():
        temperature = _temperature(observation_id)
        assert row.uncertainty.verbatim is not None, observation_id
        assert Decimal(str(row.uncertainty.verbatim["sigma"])) == _SIGMA_BY_T[
            temperature
        ], observation_id


def test_chang_derge_migrated_uncertainty_sigma_pin_rejects_mutation(monkeypatch):
    original = migrate.load_yaml
    changed_id = "chang_derge_1947_t14_0045_1575"

    def wrong_sigma(path):
        document = original(path)
        if path == EXTRACT:
            row = next(
                row
                for row in document["species"]["SiO2"]["observations"]
                if row["observation_id"] == changed_id
            )
            row["uncertainty"]["sigma"] = "0.0354"
        return document

    monkeypatch.setattr(migrate, "load_yaml", wrong_sigma)
    with pytest.raises(AssertionError, match=changed_id):
        test_chang_derge_migrated_uncertainty_sigma_pin()
