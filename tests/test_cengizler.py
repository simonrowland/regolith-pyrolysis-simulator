"""Cengizler (1993), part 002, Table X, folios 135–142."""

from decimal import Decimal

import pytest
import yaml

from simulator.battery.enums import Engine, Fo2Mode, NoticeKind, RefusalReason
from simulator.battery.migrate import convert_pressure_to_pa, wt_pct_to_mole_fraction
from simulator.battery.score import flagged_strata, load_score_context, score_store
from tests.battery.test_migrate import REPO_ROOT, _migrate_real_extract
from tools.validate_literature_extracts import validate_extract_document

NAME = "cengizler-thesis-mno-activities.yaml"
# Page images, in table order (MnO, CaO, MgO, SiO2, Al2O3, activity).
PINS = {
    1: (43, 6.07, 26.08, 12.29, 50.26, 5.27, 0.013),
    30: (44, 6.32, 17.73, 10.90, 59.77, 5.28, 0.011),
    63: (45, 17.31, 31.64, 8.61, 36.53, 5.91, 0.067),
    88: (46, 12.64, 28.50, 8.07, 42.25, 5.54, 0.034),
    112: (47, 26.34, 22.00, 11.00, 36.63, 4.03, 0.088),
    126: (48, 12.10, 25.03, 7.13, 50.92, 4.82, 0.035),
    151: (49, 14.86, 23.90, 6.37, 49.72, 5.15, 0.038),
    194: (50, 25.53, 30.61, 0.31, 38.20, 5.36, 0.138),
}
DERIVED = {
    108: ("MnO", 17.87),
    137: ("SiO2", 41.81),
    158: ("SiO2", 38.66),
    181: ("MnO", 16.87),
}


def _assert_pressure(obs, n):
    pressure = "4.76e-7" if n <= 29 else "5.80e-8"
    assert obs.identity.fO2_Pa.value == convert_pressure_to_pa(pressure, "atm")[0]


def test_table_x(tmp_path):
    doc = yaml.safe_load((REPO_ROOT / "data/literature/extracts" / NAME).read_text())
    assert validate_extract_document(
        doc, expected_source_id=NAME.removesuffix(".yaml"), check_fidelity_match=True
    ) == []
    rows = doc["species"]["MnO"]["observations"]
    result = _migrate_real_extract(tmp_path, NAME, write=True)
    migrated = {key.split("::")[-1]: obs for key, obs in result.observations.items()}
    assert len(migrated) == len(rows) == 194
    for n, row in enumerate(rows, 1):
        obs = migrated[f"cengizler_X_{n}"]
        assert obs.identity.temperature_K.value == Decimal("1773.15")
        _assert_pressure(obs, n)
        assert obs.identity.reference_state.value.endmember.phase.value == "l"
        assert Decimal(str(obs.uncertainty.verbatim["value"])) == Decimal("0.16")
        assert obs.uncertainty.verbatim["confidence_level"] == "not_stated"
        assert obs.value.point == Decimal(str(row["values"]["activity"]))
        assert row["locator"]["line_range"] == f"{n + 1}-{n + 1}"
        state = row["point_conditions"]["composition"]["state"]
        if n in (159, 160):
            assert state == {"tag": "unknown", "reason": "illegible"}
            assert obs.identity.composition.reason == "illegible"
            continue
        components = state["value"]["components"]
        expected = wt_pct_to_mole_fraction(
            {k: Decimal(str(v)) for k, v in components.items()}
        )
        assert obs.identity.composition.value.components == expected.components
        if n in PINS:
            page, *amounts, activity = PINS[n]
            assert row["locator"]["page"] == page
            assert components == dict(zip(("MnO", "CaO", "MgO", "SiO2", "Al2O3"), amounts))
            assert row["values"]["activity"] == activity
        if n in DERIVED:
            oxide, amount = DERIVED[n]
            assert row["values"]["as_printed_mass_percent"][oxide] == "illegible"
            assert components[oxide] == amount
            assert state["value"]["basis"] == "derived_composition"
            assert obs.identity.composition.value.basis == "derived_composition"
            assert f"DERIVED {oxide}" in obs.point_conditions["composition"].locator.note

    residuals, _ = score_store(
        load_score_context(tmp_path / "tree"), engines=(Engine.INTERNAL_ANALYTICAL,)
    )
    shared = {
        r.reference: r for r in residuals if r.fo2_mode == Fo2Mode.SHARED_LADDER
    }
    assert shared.keys() == result.observations.keys()
    for n in DERIVED:
        residual = shared[migrated[f"cengizler_X_{n}"].observation_id]
        assert residual.numeric is not None
        assert "stated-default" in flagged_strata(residual.notices)
        notice, = [
            item for item in residual.notices
            if item.kind is NoticeKind.STATED_DEFAULT and item.stated_default.axis == "composition"
        ]
        oxide, _ = DERIVED[n]
        assert "100 mass % closure" in notice.stated_default.assumed_value
        assert f"{oxide} cell is illegible" in notice.stated_default.original_reason
        assert notice.stated_default.original_reason in notice.reason
        assert not residual.score_eligible
    for n in (159, 160):
        refusal = shared[migrated[f"cengizler_X_{n}"].observation_id].refusal
        assert refusal.reason == RefusalReason.INVALID_SOURCE
        assert refusal.detail["gaps"][0]["waypoint"] == "normalized_composition"


def test_pressure_pin_catches_unconverted_atm(tmp_path, monkeypatch):
    from simulator.battery import migrate

    def omit_conversion(value, units):
        if units == "atm":
            return Decimal(str(value)), "atm_to_Pa"
        return convert_pressure_to_pa(value, units)

    monkeypatch.setattr(migrate, "convert_pressure_to_pa", omit_conversion)
    result = _migrate_real_extract(tmp_path, NAME)
    first = next(
        o for o in result.observations.values()
        if o.observation_id.endswith("::cengizler_X_1")
    )
    with pytest.raises(AssertionError, match="fO2_Pa"):
        _assert_pressure(first, 1)
