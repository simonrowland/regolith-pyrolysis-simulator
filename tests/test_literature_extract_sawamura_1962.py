"""Sawamura 1962: flagged a(CaO) reduced from the printed Table 4 EMF cells."""

from decimal import Decimal
from pathlib import Path

import pytest

from simulator.battery import migrate
from simulator.battery.enums import Quantity, Rail
from simulator.battery.score import (
    oxygen_is_scorer_input,
    rail_for_quantity,
    temperature_of,
)


ROOT = Path(__file__).resolve().parents[1]
SOURCE_ID = "sawamura-1962-cao-activity-cao-sio2-mgo-mno"
EXTRACT = ROOT / "data/literature/extracts" / f"{SOURCE_ID}.yaml"
REFERENCE = "sawamura_1962_reference_bath_483mV"
CONTEXT_ANCHOR = "sawamura_1962_t4_al2o3_10_r0p6"
# Printed Table 4 cells: one Al2O3, one MgO, one MnO.
PINS = {
    "sawamura_1962_a_al2o3_10_r0p6": "30",
    "sawamura_1962_a_mgo_5_r1p2": "235",
    "sawamura_1962_a_mno_10_r1p2": "280",
}


def activity_from_emf(emf: str) -> Decimal:
    """log10(a) = -(483 - E) / 186, with E the printed cell in mV."""
    return Decimal(10) ** (-(Decimal("483") - Decimal(emf)) / Decimal("186"))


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


def _scorable(row) -> bool:
    quantity = row.identity.quantity
    if not quantity.is_value or quantity.value is not Quantity.ACTIVITY:
        return False
    if row.admission.status.value != "admitted":
        return False
    phase = row.identity.species.phase
    if not phase.is_value or phase.value.value != "l":
        return False
    composition = row.identity.composition
    if composition is None or not composition.is_value:
        return False
    needs_oxygen, _why, _redox = oxygen_is_scorer_input(
        row.identity, composition.value
    )
    return not needs_oxygen


def test_sawamura_1962_derived_cao_activities():
    document = migrate.load_yaml(EXTRACT)
    lime = document["species"]["CaO"]
    context = {row["observation_id"]: row for row in lime["context"]}
    observations = {row["observation_id"]: row for row in lime["observations"]}
    assert len(context) == 42
    assert len(observations) == 43
    anchor = context[CONTEXT_ANCHOR]
    assert anchor["locator"]["page"] == 2
    assert anchor["locator"]["published_page"] == 9
    assert anchor["locator"]["table"] == "4"
    assert anchor["values"]["emf_mV"] == "30", (
        f"{CONTEXT_ANCHOR} printed emf_mV {anchor['values']['emf_mV']} != 30"
    )
    assert anchor["values"]["analysis_sample"] == "11"
    assert anchor["values"]["composition_wt_pct"] == {
        "CaO": "32.6",
        "SiO2": "54.5",
        "Al2O3": "10.1",
    }
    assert "activity" not in anchor["values"]
    assert anchor["values"]["relation_as_printed"] == "log a_CaO = -E°(mV)/186"
    assert anchor["values"]["reference_bath_mV_as_printed"] == "483"
    relation = document["experiments"][0]["conditions"]["relation_as_printed"]
    assert relation["state"]["value"] == "log a_CaO = -E°(mV)/186"

    reference = observations[REFERENCE]
    assert reference["values"]["emf_mV"] == "483"
    assert reference["values"]["emf_as_printed"] == "483"
    assert reference["values"]["quantity"] == "observed_emf"
    assert reference["values"]["admission_status"] == "typed_refusal"
    assert reference["values"]["method_class"] == "measured_direct"
    assert reference["locator"]["published_page"] == 8
    assert reference["locator"]["section"] == "III"

    families = {"Al2O3": 0, "MgO": 0, "MnO": 0}
    activities = []
    for observation_id, row in observations.items():
        if observation_id == REFERENCE:
            continue
        activities.append(row)
        oxide = row["values"]["preparation_third_oxide"]
        families[oxide] += 1
        emf = row["values"]["emf_mV"]
        assert Decimal(row["values"]["activity"]) == activity_from_emf(emf), observation_id
        assert row["values"]["emf_as_printed"] == emf, observation_id
        assert row["values"]["method_class"] == "measured_reduced", observation_id
        assert row["values"]["admission_status"] == "admitted", observation_id
        assert row["values"]["flag"] == "unprinted_standard_emf_subtraction", observation_id
        assert row["values"]["quantity"] == "activity", observation_id
        assert row["derived_from"] == [REFERENCE], observation_id
        assert row["derivation"]["inputs"] == [REFERENCE], observation_id
        assert row["derivation"]["relation"] == (
            "log10(a_CaO) = -(483 mV - E_mV) / 186 mV"
        ), observation_id
        assert "E° = 483 - E" in row["derivation"]["note"], observation_id
        assert "185.84" in row["derivation"]["note"], observation_id
        assert row["standard_state"]["endmember"]["polymorph"]["value"] == "lime"
        assert row["standard_state_as_printed"] == "固相の純CaO"
        context_id = row["values"]["emf_context_observation_id"]
        assert context[context_id]["values"]["emf_mV"] == emf, observation_id
        if oxide == "MnO":
            assert row["values"]["fO2_flag"] == "page_states_no_oxygen_fugacity"
        else:
            assert "fO2_flag" not in row["values"]
    assert len(activities) == 42
    assert families == {"Al2O3": 18, "MgO": 14, "MnO": 10}

    for observation_id, emf in PINS.items():
        row = observations[observation_id]
        assert row["values"]["emf_mV"] == emf
        assert Decimal(row["values"]["activity"]) == activity_from_emf(emf)

    mgo = observations["sawamura_1962_a_mgo_5_r1p2"]
    printed_sum = sum(
        (Decimal(amount) for amount in mgo["values"]["composition_wt_pct"].values()),
        Decimal("0"),
    )
    assert printed_sum == Decimal("94.51")

    rows = _migrated()
    assert len(rows) == 43
    assert not rows[REFERENCE].identity.quantity.is_value
    assert rows[REFERENCE].value.point is None
    for observation_id, emf in PINS.items():
        migrated = rows[observation_id]
        assert migrated.value.point == activity_from_emf(emf), observation_id
        assert migrated.identity.quantity.value is Quantity.ACTIVITY
        assert migrated.identity.species.phase.value.value == "l"
        assert temperature_of(migrated.identity) == Decimal("1873.15")
        endmember = migrated.identity.reference_state.value.endmember
        polymorph = endmember.polymorph.value
        assert getattr(polymorph, "value", polymorph) == "lime"
        assert (
            rail_for_quantity(Quantity.ACTIVITY, species_formula="CaO")
            is Rail.MELT_ACTIVITY
        )
    assert rows["sawamura_1962_a_mgo_5_r1p2"].identity.composition.is_unknown
    assert "94.51" in rows["sawamura_1962_a_mgo_5_r1p2"].identity.composition.reason
    assert rows["sawamura_1962_a_mno_10_r1p2"].identity.fO2_Pa.is_unknown
    assert rows["sawamura_1962_a_al2o3_10_r0p6"].identity.composition.is_value
    assert sum(1 for row in rows.values() if _scorable(row)) == 31


def test_sawamura_1962_pin_rejects_flipped_activity_sign(monkeypatch):
    original = migrate.load_yaml

    def flipped_sign(path):
        document = original(path)
        if path == EXTRACT:
            anchor = next(
                row
                for row in document["species"]["CaO"]["observations"]
                if row["observation_id"] == "sawamura_1962_a_al2o3_10_r0p6"
            )
            emf = anchor["values"]["emf_mV"]
            anchor["values"]["activity"] = format(
                Decimal(10) ** ((Decimal("483") - Decimal(emf)) / Decimal("186")),
                "f",
            )
        return document

    monkeypatch.setattr(migrate, "load_yaml", flipped_sign)
    with pytest.raises(AssertionError, match="sawamura_1962_a_al2o3_10_r0p6"):
        test_sawamura_1962_derived_cao_activities()


def test_sawamura_1962_pin_rejects_mutated_emf(monkeypatch):
    original = migrate.load_yaml

    def wrong_emf(path):
        document = original(path)
        if path == EXTRACT:
            anchor = next(
                row
                for row in document["species"]["CaO"]["context"]
                if row["observation_id"] == CONTEXT_ANCHOR
            )
            anchor["values"]["emf_mV"] = "31"
        return document

    monkeypatch.setattr(migrate, "load_yaml", wrong_emf)
    with pytest.raises(AssertionError, match="30"):
        test_sawamura_1962_derived_cao_activities()
