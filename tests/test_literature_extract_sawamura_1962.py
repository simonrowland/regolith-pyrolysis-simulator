"""Sawamura 1962: printed EMF and compositions, not a converted activity."""

from pathlib import Path

import pytest

from simulator.battery import migrate


ROOT = Path(__file__).resolve().parents[1]
SOURCE_ID = "sawamura-1962-cao-activity-cao-sio2-mgo-mno"
EXTRACT = ROOT / "data/literature/extracts" / f"{SOURCE_ID}.yaml"
ANCHOR = "sawamura_1962_t4_al2o3_10_r0p6"


def _document():
    return migrate.load_yaml(EXTRACT)


def test_sawamura_1962_prints_emf_not_activity():
    document = _document()
    lime = document["species"]["CaO"]
    assert lime["observations"] == []
    context = {row["observation_id"]: row for row in lime["context"]}
    assert len(context) == 42
    anchor = context[ANCHOR]
    assert anchor["locator"]["page"] == 2
    assert anchor["locator"]["published_page"] == 9
    assert anchor["locator"]["table"] == "4"
    assert anchor["values"]["emf_mV"] == "30"
    assert anchor["values"]["analysis_sample"] == "11"
    assert anchor["values"]["composition_wt_pct"] == {
        "CaO": "32.6",
        "SiO2": "54.5",
        "Al2O3": "10.1",
    }
    assert anchor["values"]["relation_as_printed"] == "log a_CaO = -E°(mV)/186"
    assert anchor["values"]["reference_bath_mV_as_printed"] == "483"
    assert "activity" not in anchor["values"]
    mgo = context["sawamura_1962_t4_mgo_5_r1p2"]
    assert mgo["values"]["emf_mV"] == "235"
    assert mgo["values"]["analysis_sample"] == "37"
    relation = document["experiments"][0]["conditions"]["relation_as_printed"]
    assert relation["state"]["value"] == "log a_CaO = -E°(mV)/186"

    reader = migrate.Migrator(root=ROOT, index={}, aliases={})
    reader._migrate_extract(EXTRACT)
    reader.finalize()
    assert not reader.result.validation.hard_issues, reader.result.validation.hard_issues
    assert reader.result.observations == {}


def test_sawamura_1962_pin_rejects_mutated_emf(monkeypatch):
    original = migrate.load_yaml

    def wrong_emf(path):
        document = original(path)
        if path == EXTRACT:
            anchor = next(
                row
                for row in document["species"]["CaO"]["context"]
                if row["observation_id"] == ANCHOR
            )
            anchor["values"]["emf_mV"] = "31"
        return document

    monkeypatch.setattr(migrate, "load_yaml", wrong_emf)
    with pytest.raises(AssertionError, match="30"):
        test_sawamura_1962_prints_emf_not_activity()
