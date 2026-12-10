"""Pins the Table 3 copper isotope series and its sample-wise reduction."""

from decimal import Decimal
from pathlib import Path

import yaml

from simulator.battery.migrate import Migrator


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/florin-2025-cu-silicate-evaporation.yaml"


def test_florin_2025_isotope_series_and_isolated_migration() -> None:
    payload = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    observations = payload["species"]["Cu"]["observations"]
    by_id = {row["observation_id"]: row for row in observations}
    direct = by_id["florin_2025_table_3_cu_isotope_delta_erm633"]
    reduced = by_id["florin_2025_table_3_cu_isotope_delta_sc"]
    baseline = by_id["florin_2025_table_3_starting_isotope_composition"]
    direct_points = direct["values"]["points"]
    reduced_points = reduced["values"]["points"]
    assert len(direct_points) == len(reduced_points) == 24
    assert direct_points[0]["sample"] == "Cu12.1"
    assert direct_points[-1]["sample"] == "Cu15.6"
    assert baseline["values"]["points"][0]["isotope_delta_delta65CuERM633_permil"] == 0.16
    assert direct_points[0]["isotope_delta_delta65CuERM633_permil"] == 0.39
    assert reduced_points[0]["isotope_delta_Delta65CuSC_permil"] == 0.23
    assert all(
        round(source["isotope_delta_delta65CuERM633_permil"] - 0.16, 2)
        == result["isotope_delta_Delta65CuSC_permil"]
        for source, result in zip(direct_points, reduced_points, strict=True)
    )
    assert all(point["two_sigma_permil"] > 0 for point in direct_points + reduced_points)
    assert direct_points[0]["log_fO2"] == -0.68
    elemental = by_id["florin_2025_table_3_elemental_residue_rows"]["values"]["series"]
    assert len(elemental) == 50
    assert elemental[0]["residue_ppm"] == "20653"
    assert elemental[0]["f_Cu_as_printed"] == "0.95"
    assert elemental[0]["S_ug_g_as_printed"] == "—"
    assert elemental[37]["S_ug_g_as_printed"] == "b.d.l."

    table1 = next(
        row
        for row in payload["species"]["Cu"]["context"]
        if row["observation_id"] == "florin_2025_table_1_starting_glass_composition"
    )
    table1_locator = table1["locator"]
    table1 = table1["values"]["rows"]
    assert table1_locator["source_sha256"] == (
        "c994322a991551d8b3f7c452dcee592d89232f05fc034b55afdedf5116627a4e"
    )
    assert table1_locator["page"] == 3
    assert table1_locator["table"] == "1"
    cu_start = {
        "SiO2": "43.8",
        "Al2O3": "13.51",
        "MgO": "9.49",
        "CaO": "20.58",
        "B2O3": "9.6",
        "CuO": str(Decimal(table1[5]["Cu_series_mean"]) / Decimal("10000")),
    }
    cus_start = {
        "SiO2": "45.3",
        "Al2O3": "14.07",
        "MgO": "7.4",
        "CaO": "20.77",
        "B2O3": "10.5",
        "CuO": str(Decimal(table1[5]["CuS_series_mean"]) / Decimal("10000")),
        "S": str(Decimal(table1[6]["CuS_series_mean"]) / Decimal("10000")),
    }
    assert table1[5]["Cu_series_mean"] == 21740
    assert table1[5]["CuS_series_mean"] == 9221
    assert table1[6]["CuS_series_mean"] == 4890
    assert all("composition_wt_pct" not in pin["path"] for pin in payload["fidelity_samples"])
    for index, row in enumerate(elemental):
        expected = cu_start if index < 25 else cus_start
        source_composition = row["point_conditions"]["starting_composition"]
        assert source_composition["state"]["value"] == expected
        assert "derived-unit-conversion" in source_composition["locator"]["note"]
        assert source_composition["locator"]["source_sha256"] == (
            "c994322a991551d8b3f7c452dcee592d89232f05fc034b55afdedf5116627a4e"
        )

    migrator = Migrator(root=ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    assert not migrator.result.validation.hard_issues
    migrated = list(migrator.result.observations.values())
    assert len(migrated) == 99
    sample_observations = [
        row for row in migrated
        if row.observation_id.split("::")[1] in {
            "florin_2025_table_3_cu_isotope_delta_erm633",
            "florin_2025_table_3_cu_isotope_delta_sc",
        }
    ]
    assert len(sample_observations) == 48
    assert {row.identity.species.formula for row in sample_observations} == {"Cu"}
    assert all(
        str(row.identity.temperature_K.value)
        in {"1473.15", "1573.15", "1673.15", "1773.15"}
        for row in sample_observations
    )
    assert all("delta_fmq" in row.point_conditions for row in sample_observations)
    assert all(row.point_conditions["delta_fmq"].locator.page == 6 for row in sample_observations)
    assert all("log_fO2" in row.point_conditions for row in sample_observations)
    assert all(row.point_conditions["log_fO2"].locator.page == 6 for row in sample_observations)
    residue_points = [row for row in migrated if row.observation_id.split("::")[1] == "florin_2025_table_3_elemental_residue_rows"]
    assert len(residue_points) == 50
    assert residue_points[0].value.point == 20653
    for index, migrated_row in enumerate(residue_points):
        expected = cu_start if index < 25 else cus_start
        starting = migrated_row.point_conditions["starting_composition"]
        assert starting.state.is_value
        assert starting.state.value == {
            component: Decimal(amount) for component, amount in expected.items()
        }
        assert starting.locator.page == 3
        assert "derived-unit-conversion" in starting.locator.note
