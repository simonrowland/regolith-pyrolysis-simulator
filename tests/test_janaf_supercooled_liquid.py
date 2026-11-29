"""Marker-derived contracts for JANAF supercooled-liquid fusion values."""

from decimal import Decimal
import warnings

import pytest

from simulator.battery.generators.janaf import (
    janaf_fusion_enthalpy,
    janaf_fusion_entropy,
)
from simulator.reference_data import janaf


def _registered_marked_pairs():
    for oxide, (solid, liquid) in janaf._FUSION_TABLES.items():
        marker = janaf._janaf_glass_liquid_marker(liquid)
        if marker is not None:
            yield oxide, solid, liquid, marker


def _raw_property(table_id: str, property_name: str, temperature: Decimal) -> Decimal:
    if property_name == "formation_gibbs_energy":
        points, _digest = janaf._fusion_table_points(table_id)
        missing = janaf._fusion_missing_gibbs_temperatures(table_id)
        return janaf._interpolate_formation_gibbs(points, temperature, missing)
    points, _digest, missing = janaf.janaf_fusion_property_points(
        table_id, property_name
    )
    missing_node = janaf._missing_node_for_interpolation(points, missing, temperature)
    assert missing_node is None, f"{table_id} {property_name} missing at {missing_node} K"
    return janaf._interpolate_table_points(points, temperature)


def _row_at(table_id: str, temperature: Decimal):
    rows, _digest = janaf._checked_fusion_table_rows(table_id)
    return next(
        row
        for row in rows
        if Decimal(str(row["temperature"]["value"])) == temperature
    )


def _cell(row, property_name: str) -> Decimal:
    value = row[property_name]["value"]
    assert value is not None
    return Decimal(str(value))


def _marker_from_raw_table(table_id: str):
    table, _digest = janaf._checked_compiled_table_document(table_id)
    marker_line = next(
        item["raw_line"]
        for item in table["parse_ambiguities"]
        if str(item.get("raw_line") or "").split("\t")[-1].strip().upper()
        == "GLASS <--> LIQUID"
    )
    fields = marker_line.split("\t")
    temperature, entropy, gibbs_function, enthalpy = (
        Decimal(fields[0]),
        Decimal(fields[2]),
        Decimal(fields[3]),
        Decimal(fields[4]),
    )
    rows, _digest = janaf._checked_fusion_table_rows(table_id)
    liquid_row = min(
        (
            row
            for row in rows
            if Decimal(str(row["temperature"]["value"])) > temperature
        ),
        key=lambda row: Decimal(str(row["temperature"]["value"])),
    )
    cp = _cell(liquid_row, "heat_capacity")
    return temperature, entropy, gibbs_function, enthalpy, cp


def _expected_extended_values(table_id: str, temperature: Decimal):
    Tg, marker_entropy, _gibbs_function, marker_enthalpy, cp = (
        _marker_from_raw_table(table_id)
    )
    assert temperature < Tg
    row = _row_at(table_id, temperature)
    enthalpy = marker_enthalpy + cp * (temperature - Tg) / Decimal(1000)
    entropy = marker_entropy + cp * (temperature / Tg).ln()
    gibbs = enthalpy - temperature * entropy / Decimal(1000)
    glass_gibbs = _cell(row, "enthalpy_increment") - temperature * _cell(
        row, "entropy"
    ) / Decimal(1000)
    return row, enthalpy, entropy, gibbs, gibbs - glass_gibbs


def test_registered_markers_have_usable_liquid_side_rows():
    pairs = tuple(_registered_marked_pairs())
    assert {
        "Fe-019",
        "Al-100",
        "O-044",
        "Cr-015",
        "Mg-009",
        "Ca-028",
    }.issubset({liquid for _oxide, _solid, liquid, _marker in pairs})
    for _oxide, _solid, liquid, marker in pairs:
        assert marker.liquid_heat_capacity_J_per_mol_K.is_finite()
        assert marker.source_band_K[0] == marker.temperature_K
        assert marker.source_band_K[1] > marker.temperature_K


@pytest.mark.parametrize(
    ("oxide", "solid", "liquid", "marker"),
    tuple(_registered_marked_pairs()),
)
def test_marked_pair_values_flags_and_continuity(oxide, solid, liquid, marker):
    Tg = marker.temperature_K
    below = Tg - Decimal("0.001")
    above = Tg + Decimal("0.001")
    near_below = Tg - Decimal("0.000001")
    raw_marker = _raw_property(liquid, "formation_gibbs_energy", Tg)
    marker_hinc = marker.enthalpy_increment_kJ_per_mol
    marker_entropy = marker.entropy_J_per_mol_K

    at = janaf._janaf_fusion_property_value(
        liquid, "formation_gibbs_energy", Tg
    )
    above_value, above_flags = janaf._janaf_fusion_property_value(
        liquid, "formation_gibbs_energy", above
    )
    assert at == (raw_marker, ())
    assert above_value == _raw_property(liquid, "formation_gibbs_energy", above)
    assert above_flags == ()

    below_value, below_flags = janaf._janaf_fusion_property_value(
        liquid, "formation_gibbs_energy", below
    )
    assert [flag.kind for flag in below_flags] == ["extrapolated_supercooled_liquid"]
    assert below_flags[0].marker_temperature_K == Tg
    assert below_flags[0].temperature_K == below
    assert below_flags[0].source_band_K == marker.source_band_K
    near_g, near_flags = janaf._janaf_fusion_property_value(
        liquid, "formation_gibbs_energy", near_below
    )
    near_hinc, near_h_flags = janaf._janaf_fusion_property_value(
        liquid, "enthalpy_increment", near_below
    )
    near_entropy, near_s_flags = janaf._janaf_fusion_property_value(
        liquid, "entropy", near_below
    )
    assert near_flags and near_h_flags and near_s_flags
    assert abs(near_g - raw_marker) < Decimal("0.00001")
    assert abs(near_hinc - marker_hinc) < Decimal("0.00001")
    assert abs(near_entropy - marker_entropy) < Decimal("0.00001")
    corrections = janaf._janaf_supercooled_correction_points(
        liquid, "formation_gibbs_energy"
    )
    assert corrections[-1] == (Tg, Decimal(0))
    assert below_value == _raw_property(
        liquid, "formation_gibbs_energy", below
    ) + janaf._interpolate_table_points(corrections, below)

    below_rows = [
        Decimal(str(row["temperature"]["value"]))
        for row in janaf._checked_fusion_table_rows(liquid)[0]
        if row.get("temperature", {}).get("value") is not None
        and Decimal(str(row["temperature"]["value"])) < Tg
        and row.get("enthalpy_increment", {}).get("value") is not None
        and row.get("entropy", {}).get("value") is not None
        and row.get("formation_gibbs_energy", {}).get("value") is not None
        and row.get("formation_enthalpy", {}).get("value") is not None
    ]
    node = max(below_rows)
    row, h_ext, s_ext, g_ext, g_correction = _expected_extended_values(liquid, node)
    assert janaf._janaf_fusion_property_value(
        liquid, "formation_gibbs_energy", node
    )[0] == _cell(row, "formation_gibbs_energy") + g_correction
    assert janaf._janaf_fusion_property_value(
        liquid, "enthalpy_increment", node
    )[0] == h_ext
    assert janaf._janaf_fusion_property_value(liquid, "entropy", node)[0] == s_ext
    assert janaf._janaf_fusion_property_value(
        liquid, "formation_enthalpy", node
    )[0] == _cell(row, "formation_enthalpy") + h_ext - _cell(
        row, "enthalpy_increment"
    )
    assert janaf._janaf_fusion_property_value(
        liquid, "heat_capacity", node
    )[0] == marker.liquid_heat_capacity_J_per_mol_K
    for property_name in (
        "formation_enthalpy",
        "enthalpy_increment",
        "entropy",
        "heat_capacity",
    ):
        for temperature in (Tg, above):
            value, flags = janaf._janaf_fusion_property_value(
                liquid, property_name, temperature
            )
            assert value == _raw_property(liquid, property_name, temperature)
            assert flags == ()
        assert janaf._janaf_supercooled_correction_points(
            liquid, property_name
        )[-1] == (Tg, Decimal(0))

    # Interpolation below Tg is table value plus the linearly interpolated
    # table-node delta, ending at the exact zero-delta Tg node.
    midpoint = (node + Tg) / Decimal(2)
    midpoint_delta = g_correction * (Tg - midpoint) / (Tg - node)
    assert janaf._janaf_fusion_property_value(
        liquid, "formation_gibbs_energy", midpoint
    )[0] == _raw_property(liquid, "formation_gibbs_energy", midpoint) + midpoint_delta
    assert janaf._janaf_fusion_property_value(
        liquid, "formation_gibbs_energy", node
    )[0] < _cell(row, "formation_gibbs_energy")

    fusion_at = janaf._janaf_fusion_energy_for_pair(oxide, solid, liquid, Tg)
    fusion_below = janaf._janaf_fusion_energy_for_pair(oxide, solid, liquid, node)
    fusion_near_below = janaf._janaf_fusion_energy_for_pair(
        oxide, solid, liquid, near_below
    )
    fusion_above = janaf._janaf_fusion_energy_for_pair(oxide, solid, liquid, above)
    assert fusion_at.delta_g_fus_kJ_per_mol == (
        _raw_property(liquid, "formation_gibbs_energy", Tg)
        - _raw_property(solid, "formation_gibbs_energy", Tg)
    )
    assert fusion_above.delta_g_fus_kJ_per_mol == (
        _raw_property(liquid, "formation_gibbs_energy", above)
        - _raw_property(solid, "formation_gibbs_energy", above)
    )
    assert not fusion_at.flags
    assert [flag.kind for flag in fusion_below.flags][0] == (
        "extrapolated_supercooled_liquid"
    )
    assert [flag.kind for flag in fusion_near_below.flags][0] == (
        "extrapolated_supercooled_liquid"
    )
    assert abs(
        fusion_near_below.delta_g_fus_kJ_per_mol
        - fusion_at.delta_g_fus_kJ_per_mol
    ) < Decimal("0.00001")
    assert not fusion_above.flags

    for temperature, fusion in ((node, fusion_below), (near_below, fusion_near_below)):
        delta_h_J, _low, _high, _solid, _liquid, _hashes = janaf_fusion_enthalpy(
            oxide, temperature
        )
        delta_s_J, _crossing = janaf_fusion_entropy(oxide, temperature)
        assert abs(
            fusion.delta_g_fus_kJ_per_mol
            - (delta_h_J - temperature * delta_s_J) / Decimal(1000)
        ) < Decimal("0.01")
        if delta_s_J <= 0:
            assert "supercooled_entropy_nonphysical" in {
                flag.kind for flag in fusion.flags
            }


def test_every_registered_pair_remains_callable_on_its_shared_grid():
    marked_liquids = {
        liquid: marker
        for _oxide, _solid, liquid, marker in _registered_marked_pairs()
    }
    for oxide, (solid, liquid) in janaf._FUSION_TABLES.items():
        marker = marked_liquids.get(liquid)
        solid_points, _solid_digest = janaf._fusion_table_points(solid)
        liquid_points, _liquid_digest = janaf._fusion_table_points(liquid)
        common = sorted(
            {t for t, _value in solid_points}
            & {t for t, _value in liquid_points}
        )
        assert common
        for temperature in common:
            fusion = janaf._janaf_fusion_energy_for_pair(
                oxide, solid, liquid, temperature
            )
            expected_flag = marker is not None and temperature < marker.temperature_K
            assert bool(fusion.flags) is expected_flag
            if marker is None or temperature >= marker.temperature_K:
                assert fusion.delta_g_fus_kJ_per_mol == (
                    _raw_property(liquid, "formation_gibbs_energy", temperature)
                    - _raw_property(solid, "formation_gibbs_energy", temperature)
                )
            if marker is not None and temperature < marker.temperature_K:
                assert fusion.flags[0].kind == "extrapolated_supercooled_liquid"
            solid_row, liquid_row = _row_at(solid, temperature), _row_at(
                liquid, temperature
            )
            if all(
                row.get("formation_enthalpy", {}).get("value") is not None
                for row in (solid_row, liquid_row)
            ):
                janaf_fusion_enthalpy(oxide, temperature)
            if all(
                row.get("entropy", {}).get("value") is not None
                for row in (solid_row, liquid_row)
            ):
                janaf_fusion_entropy(oxide, temperature)


def test_nonround_sro_pair_uses_table_marker_without_registration():
    marker = janaf._janaf_glass_liquid_marker("O-014")
    assert marker is not None
    assert marker.temperature_K == Decimal("2000.010")
    value, flags = janaf._janaf_fusion_gibbs_for_pair_tables(
        "O-013", "O-014", marker.temperature_K - Decimal("1")
    )
    assert value.is_finite()
    assert flags and flags[0].kind == "extrapolated_supercooled_liquid"


def test_marker_rows_match_the_h_minus_ts_reference_convention():
    for _oxide, solid, liquid, marker in _registered_marked_pairs():
        Tg, entropy, gibbs_function, enthalpy, cp = _marker_from_raw_table(liquid)
        marker_g = enthalpy - Tg * entropy / Decimal(1000)
        printed_g = -Tg * gibbs_function / Decimal(1000)
        assert abs(marker_g - printed_g) < Decimal("0.002")
        assert cp == marker.liquid_heat_capacity_J_per_mol_K

        # Crystal and liquid formation-Gibbs differences cancel the same
        # elemental references because both tables have the same formula.
        common = {
            t for t, _g in janaf._fusion_table_points(solid)[0]
        } & {t for t, _g in janaf._fusion_table_points(liquid)[0]}
        shared = max(
            t
            for t in common
            if t < Tg
            and all(
                _row_at(table_id, t).get(key, {}).get("value") is not None
                for table_id in (solid, liquid)
                for key in (
                    "formation_gibbs_energy",
                    "formation_enthalpy",
                    "entropy",
                )
            )
        )
        delta_g = _raw_property(liquid, "formation_gibbs_energy", shared) - _raw_property(
            solid, "formation_gibbs_energy", shared
        )
        delta_h = _raw_property(liquid, "formation_enthalpy", shared) - _raw_property(
            solid, "formation_enthalpy", shared
        )
        delta_s = _raw_property(liquid, "entropy", shared) - _raw_property(
            solid, "entropy", shared
        )
        assert abs(delta_g - (delta_h - shared * delta_s / Decimal(1000))) < Decimal(
            "0.01"
        )


def test_every_repaired_janaf_cell_is_reported_and_missing_enthalpy_is_not_zeroed():
    repaired_rows = set()
    report_lines = []
    table_ids = sorted(
        {table_id for pair in janaf._FUSION_TABLES.values() for table_id in pair}
    )
    for table_id in table_ids:
        rows, _digest = janaf._checked_fusion_table_rows(table_id)
        for row in rows:
            temperature = row.get("temperature")
            if not isinstance(temperature, dict):
                continue
            t_value = temperature.get("value")
            if t_value is None:
                continue
            t = Decimal(str(t_value))
            for property_name, cell in row.items():
                if property_name == "temperature" or not isinstance(cell, dict):
                    continue
                locator = cell.get("locator") or {}
                repair = locator.get("parse_repair")
                if repair is None:
                    continue
                repaired_rows.add((table_id, t))
                report_lines.append(
                    f"REPAIRED {table_id} {t} {property_name} "
                    f"rule={repair} stored={cell.get('value')} "
                    f"as_published={cell.get('as_published')} "
                    f"raw={locator.get('raw_line') or locator.get('raw_tail_tokens')} "
                    f"reason={locator.get('parse_repair_reason')}"
                )
                points, _digest, missing = janaf.janaf_fusion_property_points(
                    table_id, property_name
                )
                values_at_row = [value for point_t, value in points if point_t == t]
                if cell.get("value") is None:
                    assert t in missing
                    assert not values_at_row
                    if property_name == "formation_enthalpy":
                        with pytest.raises(ValueError):
                            janaf._janaf_fusion_property_value(
                                table_id, property_name, t
                            )
                        for oxide, pair in janaf._FUSION_TABLES.items():
                            if table_id in pair:
                                with pytest.raises(ValueError):
                                    janaf_fusion_enthalpy(oxide, t)
                else:
                    stored = Decimal(str(cell["value"]))
                    assert t not in missing
                    assert values_at_row == [stored]
                    if property_name in {
                        "formation_gibbs_energy",
                        "log10_formation_equilibrium_constant",
                    }:
                        other_name = (
                            "log10_formation_equilibrium_constant"
                            if property_name == "formation_gibbs_energy"
                            else "formation_gibbs_energy"
                        )
                        other_cell = row.get(other_name) or {}
                        other_value = other_cell.get("value")
                        if other_value is not None:
                            formation_gibbs = (
                                stored
                                if property_name == "formation_gibbs_energy"
                                else Decimal(str(other_value))
                            )
                            log_k = (
                                stored
                                if property_name
                                == "log10_formation_equilibrium_constant"
                                else Decimal(str(other_value))
                            )
                            expected_log_k = -formation_gibbs * Decimal(1000) / (
                                janaf.JANAF_R_J_MOL_K * t * Decimal(10).ln()
                            )
                            assert abs(expected_log_k - log_k) < Decimal("0.002")

    assert len(repaired_rows) == 14
    warnings.warn("\n".join(report_lines), UserWarning, stacklevel=1)


def test_flag_reaches_mre_result_and_invalid_marker_is_not_a_fallback(monkeypatch):
    result = __import__("simulator.mre_ladder", fromlist=["mre_decomposition_voltage_reference"])
    flagged = result.mre_decomposition_voltage_reference(
        "Cr2O3", temperature_K=1473.15
    )
    assert flagged is not None
    assert "flag=extrapolated_supercooled_liquid" in flagged.status
    assert "method=" in flagged.status
    assert "certified_band_K=[" in flagged.status

    def invalid_marker(_table_id):
        raise janaf.JanafFusionInvalidMarkerData("test invalid marker row")

    monkeypatch.setattr(janaf, "_janaf_glass_liquid_marker", invalid_marker)
    refused = result.mre_decomposition_voltage_reference(
        "Cr2O3", temperature_K=1473.15
    )
    assert refused is not None
    assert refused.liquid_standard_missing["invalid_marker_data"] is True
    assert "invalid_janaf_marker" in refused.status
    assert refused.voltage != refused.voltage


def test_glass_row_mutation_fails_the_shared_fusion_owner_contract(monkeypatch):
    oxide, solid, liquid, marker = next(_registered_marked_pairs())
    rows, _digest = janaf._checked_fusion_table_rows(liquid)
    temperatures = sorted(
        Decimal(str(row["temperature"]["value"]))
        for row in rows
        if row.get("temperature", {}).get("value") is not None
        and Decimal(str(row["temperature"]["value"])) < marker.temperature_K
        and row.get("formation_gibbs_energy", {}).get("value") is not None
    )
    temperature = next(
        t
        for t in temperatures
        if janaf._janaf_fusion_property_value(
            liquid, "formation_gibbs_energy", t
        )[0]
        != _raw_property(liquid, "formation_gibbs_energy", t)
    )
    corrected, _flags = janaf._janaf_fusion_property_value(
        liquid, "formation_gibbs_energy", temperature
    )
    raw_glass = _raw_property(liquid, "formation_gibbs_energy", temperature)
    crystal = _raw_property(solid, "formation_gibbs_energy", temperature)

    def corrected_pair_contract():
        fusion = janaf._janaf_fusion_energy_for_pair(
            oxide, solid, liquid, temperature
        )
        assert fusion.delta_g_fus_kJ_per_mol == corrected - crystal
        assert fusion.flags and fusion.flags[0].kind == (
            "extrapolated_supercooled_liquid"
        )

    corrected_pair_contract()

    def old_glass_reader(table_id, property_name, temperature_K, *, extrapolate=False):
        return _raw_property(table_id, property_name, temperature_K), ()

    with monkeypatch.context() as mutation:
        mutation.setattr(janaf, "_janaf_fusion_property_value", old_glass_reader)
        with pytest.raises(AssertionError):
            corrected_pair_contract()
    assert raw_glass != corrected


def test_marked_table_direct_reader_guard_and_dynamic_output_inventory(monkeypatch):
    # Discover fusion-liquid markers from compiled table data, not an oxide list.
    marked = {}
    fusion_liquid_ids = sorted(
        {liquid for _solid, liquid in janaf._FUSION_TABLES.values()}
    )
    for table_id in fusion_liquid_ids:
        table, _digest = janaf._checked_compiled_table_document(table_id)
        if any(
            isinstance(item, dict)
            and str(item.get("raw_line") or "").split("\t")[-1].strip().upper()
            == "GLASS <--> LIQUID"
            for item in table.get("parse_ambiguities") or ()
        ):
            marked[table_id] = janaf._janaf_glass_liquid_marker(table_id)

    assert marked
    for table_id, marker in marked.items():
        if marker is None:
            continue
        below_rows = [
            Decimal(str(row["temperature"]["value"]))
            for row in janaf._checked_fusion_table_rows(table_id)[0]
            if row.get("temperature", {}).get("value") is not None
            and Decimal(str(row["temperature"]["value"])) < marker.temperature_K
            and row.get("formation_gibbs_energy", {}).get("value") is not None
        ]
        if below_rows:
            probe = max(below_rows)
            value, flags = janaf._janaf_fusion_property_value(
                table_id, "formation_gibbs_energy", probe
            )
            assert flags and flags[0].kind == "extrapolated_supercooled_liquid"
            assert value != _raw_property(table_id, "formation_gibbs_energy", probe)

    # Production pure-phase and binary readers use explicit crystal/gas IDs;
    # a newly configured marked-liquid read must go through the shared owner.
    from simulator.diagnostic_helpers import binary_pot_battery
    from simulator.battery.score import _janaf_pure_solid_table_index
    from simulator.melt_backend import pure_phase_janaf_score

    fixed_ids = set(pure_phase_janaf_score.JANAF_TABLES)
    fixed_ids.update(table_id for _formula, table_id, _polymorph in _janaf_pure_solid_table_index())
    from simulator.chemistry import fo2_buffers

    fixed_ids.update(
        table_id
        for table_pair in fo2_buffers._JANAF_TABLES_BY_CALIBRATION.values()
        for table_id in table_pair
    )
    fixed_ids.add("O-001")  # source_oxygen's fixed oxygen reference
    for table_map in (
        binary_pot_battery._CELL_OXIDE_GAS_TABLES,
        binary_pot_battery._CELL_OXIDE_BUFFER_TABLES,
    ):
        fixed_ids.update(table_id for _formula, table_id in sum(table_map.values(), ()))
    assert not fixed_ids.intersection(marked)

    # The score's historically generic FeO liquid table path is a shared-owner
    # consumer. This guard probes all current marked table inputs dynamically.
    from simulator.battery.score import _janaf_formation_gibbs_J

    temperatures = []
    for table_id, marker in marked.items():
        if marker is None:
            continue
        candidates = [
            Decimal(str(row["temperature"]["value"]))
            for row in janaf._checked_fusion_table_rows(table_id)[0]
            if row.get("temperature", {}).get("value") is not None
            and Decimal(str(row["temperature"]["value"])) < marker.temperature_K
            and row.get("formation_gibbs_energy", {}).get("value") is not None
        ]
        if candidates:
            temperatures.append((table_id, max(candidates)))
    for table_id, temperature in temperatures:
        assert _janaf_formation_gibbs_J(table_id, temperature) == (
            janaf._janaf_fusion_property_value(
                table_id, "formation_gibbs_energy", temperature
            )[0]
            * Decimal(1000)
        )

    # The FeO liquid-standard log10 factor is a real consumer of Fe-019's
    # formation Gibbs value. Mutating that adapter back to the raw glass row
    # must violate its shared-owner contract.
    from simulator.battery import score as score_module
    from simulator.battery.generators.janaf import JANAF_R_J_PER_MOL_K

    feo_marker = marked["Fe-019"]
    feo_temperature = feo_marker.temperature_K - Decimal(1)
    calibration, _delta_g_w = score_module._iron_saturated_feo_calibration()
    corrected_feo_g = janaf._janaf_fusion_property_value(
        "Fe-019", "formation_gibbs_energy", feo_temperature
    )[0]
    owner_delta_g = score_module._feo_reference_delta_g_J(
        calibration.intercept_J,
        calibration.slope_J_per_mol_K,
        feo_temperature,
        calibration.fusion_tm_K,
        calibration.fusion_h_J,
        calibration.fusion_s_J_per_mol_K,
    )
    expected_factor = (
        (owner_delta_g - corrected_feo_g * Decimal(1000))
        / (JANAF_R_J_PER_MOL_K * feo_temperature)
    ).exp()

    def feo_factor_contract():
        assert score_module._feo_reference_factor(
            calibration, feo_temperature
        ) == expected_factor

    feo_factor_contract()
    with monkeypatch.context() as mutation:
        mutation.setattr(
            score_module,
            "_janaf_formation_gibbs_J",
            lambda table_id, temperature_K: _raw_property(
                table_id, "formation_gibbs_energy", temperature_K
            )
            * Decimal(1000),
        )
        with pytest.raises(AssertionError):
            feo_factor_contract()

    # Wall saturation accepts generic JANAF IDs, so its evaluated value must
    # come from the owner and preserve the prediction flag in result metadata.
    from simulator.vapour_rail import wall_saturation

    wall_flagged = []
    for table_id, temperature in temperatures:
        marker = marked[table_id]
        value, _phase, authority, _band, notices = (
            wall_saturation._janaf_record_state_with_flags(
                table_id, float(temperature)
            )
        )
        expected_kj, flags = janaf._janaf_fusion_property_value(
            table_id, "formation_gibbs_energy", temperature
        )
        assert value == (float(expected_kj) * 1000.0) / (
            wall_saturation.R_J_PER_MOL_K * float(temperature)
        )
        assert authority == "extrapolated"
        assert notices and flags
        assert marker is not None
        wall_flagged.append(table_id)

    # Sidecar fitting and migration consume observations produced by the
    # generator. Its existing glass/liquid phase split keeps glass rows out of
    # condensed-liquid fit bands; stored observations remain source rows.
    from simulator.battery.generators.compilation_thermo_fits import (
        _phase_ranges_from_janaf,
    )

    for _oxide, _solid, liquid, marker in _registered_marked_pairs():
        path = janaf.TABLES_DIR / f"{liquid}.yaml"
        record = janaf.load_table_document(path)
        ranges, _eligible = _phase_ranges_from_janaf(record, path)
        for phase_range in ranges:
            if phase_range["standard_state"] == "condensed_liquid":
                assert phase_range["T_min_K"] > float(marker.temperature_K)

    request_temperatures = (1200, 1400, 1600, 1800)
    additional_coverage_temperatures = (1000, 1300)
    moved_lines = []
    for oxide, _solid, liquid, marker in _registered_marked_pairs():
        table, _digest = janaf._checked_compiled_table_document(liquid)
        first_liquid_row = min(
            (
                row
                for row in table["values"]
                if row.get("temperature", {}).get("value") is not None
                and Decimal(str(row["temperature"]["value"])) > marker.temperature_K
            ),
            key=lambda row: Decimal(str(row["temperature"]["value"])),
        )
        cp_temperature = Decimal(str(first_liquid_row["temperature"]["value"]))
        ledger = (
            f"LEDGER {liquid} Tg={marker.temperature_K} K "
            f"H-H(Tr)={marker.enthalpy_increment_kJ_per_mol} kJ/mol "
            f"S={marker.entropy_J_per_mol_K} J/(mol K) "
            f"Cp={marker.liquid_heat_capacity_J_per_mol_K} J/(mol K) "
            f"Cp_row={cp_temperature} K source_band={marker.source_band_K} K "
            "NOT IMAGE-CHECKED"
        )
        moved_lines.append(ledger)
        for t_int in request_temperatures + additional_coverage_temperatures:
            temperature = Decimal(t_int)
            if temperature >= marker.temperature_K:
                continue
            old = _raw_property(liquid, "formation_gibbs_energy", temperature) - (
                _raw_property(_solid, "formation_gibbs_energy", temperature)
            )
            new = janaf._janaf_fusion_energy_for_pair(
                oxide, _solid, liquid, temperature
            ).delta_g_fus_kJ_per_mol
            delta = new - old
            dex = -delta * Decimal(1000) / (
                janaf.JANAF_R_J_MOL_K * temperature * Decimal(10).ln()
            )
            moved_lines.append(
                f"MOVED {oxide} {temperature} old={old} new={new} "
                f"delta={delta} dex={dex}"
            )
    warnings.warn(
        f"MARKED_TABLES {sorted(marked)}; "
        f"WALL_FLAGGED {wall_flagged}\n"
        + "\n".join(moved_lines),
        UserWarning,
        stacklevel=1,
    )
