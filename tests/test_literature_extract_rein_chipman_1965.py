from collections import Counter
from shutil import copyfile
from decimal import Decimal
from pathlib import Path

import pytest

from data.literature.build_index import load_extracts
from simulator.battery import migrate
from simulator.battery.enums import (
    EvidenceClass,
    NoticeKind,
    Quantity,
    Rail,
    ValueKind,
)
from simulator.battery.score import (
    FLAGGED_STRATUM_SOURCE_INTERNALLY_INCONSISTENT,
    flagged_strata,
    rail_for_quantity,
    temperature_of,
)


ROOT = Path(__file__).resolve().parents[1]
SOURCE_ID = "rein-chipman-1965-sio2-cao-mgo-al2o3"
EXTRACT = ROOT / "data/literature/extracts" / f"{SOURCE_ID}.yaml"
PREFIX = "rein_chipman_1965_"
FIGURE_COUNTS = {"2": 4, "4": 15, "5": 15, "12": 2, "15": 13}


def _probe_extract():
    reader = migrate.Migrator(root=ROOT, index={}, aliases={})
    reader._migrate_extract(EXTRACT)
    reader.finalize()
    result = reader.result
    assert not result.validation.hard_issues, result.validation.hard_issues
    return {
        row.observation_id.split("::")[-1].removeprefix(PREFIX): row
        for row in result.observations.values()
    }


def _assert_render_pins(rows):
    pins = {
        "fig2_sio2_1600_low": (3, "0.07943"),
        "fig2_sio2_1550_low": (3, "0.07586"),
        "fig2_sio2_1600_high": (3, "1.00"),
        "fig2_sio2_1550_high": (3, "1.00"),
        "fig4_sio2_0p90": (5, "0.90"),
        "fig5_sio2_0p90": (5, "0.90"),
        "fig15_sio2_0p9": (10, "0.90"),
        "fig12_tick_050": (9, "0.768"),
        "fig12_silica_saturation": (9, "1.00"),
        "table_iv_sio2_a": (7, "0.01000"),
        "table_iv_sio2_b": (7, "0.002455"),
        "table_iv_cao_a": (7, "0.07943"),
        "table_iv_alo1p5_a": (7, "0.25704"),
        "table_iv_cao_b": (7, "17.3780083"),
        "table_iv_alo1p5_b": (7, "1.3803843"),
        "table_iii_85_2_silica": (7, "0.46"),
        "binary_mgo_sio2_50_50": (8, "0.77"),
        "binary_mgo_activity_50_50": (8, "0.14"),
    }
    for name, (page, activity) in pins.items():
        row = rows[name]
        assert row.locator.page == page
        assert row.value.point == pytest.approx(
            Decimal(activity), rel=Decimal("0.0002")
        ), name


def test_rein_chipman_isolated_migration_and_source_pins(tmp_path):
    rows = _probe_extract()
    _assert_render_pins(rows)
    assert len(rows) == 58
    assert Counter(
        row.locator.figure
        for row in rows.values()
        if row.evidence.class_.value is EvidenceClass.FIGURE_ONLY
    ) == FIGURE_COUNTS
    assert Counter(row.value.kind for row in rows.values()) == {
        ValueKind.POINT: 58,
    }
    for name, row in rows.items():
        assert row.identity.quantity.value is Quantity.ACTIVITY
        assert row.identity.species.phase.value.value == "l"
        assert rail_for_quantity(Quantity.ACTIVITY, species_formula=row.identity.species.formula) is Rail.MELT_ACTIVITY
        assert row.identity.total_pressure_Pa.is_unknown
        assert row.locator.published_page == 414 + row.locator.page
        assert row.locator.pdf_page_index == row.locator.page - 1
        temperature = row.point_conditions["T_C"]
        assert temperature.state.is_value
        if row.locator.figure == "15":
            assert temperature.locator.page == 9
            assert temperature.locator.published_page == 423
            assert temperature.locator.figure is None
        else:
            assert temperature.locator.page == row.locator.page
        at_1550 = "1550" in name or name.startswith(("fig4_", "table_"))
        assert temperature_of(row.identity) == Decimal("1823.15" if at_1550 else "1873.15")
        if name != "table_iii_85_2_silica":
            assert row.identity.composition.is_value, name
        if row.locator.figure:
            assert row.point_conditions["digitisation_method"].state.value == "figure_read"
            width = row.point_conditions["digitisation_composition_half_width"]
            assert width.state.is_value and width.locator == row.locator
            if row.locator.figure in {"4", "5", "15"}:
                expected_width = (
                    "0.8 wt %"
                    if row.locator.figure == "15"
                    else "0.009 mole fraction"
                )
                assert width.state.value == expected_width
    inconsistent_rows = {
        "table_iv_cao_b": "log a_CaO = 1.24",
        "table_iv_alo1p5_b": "log a_AlO1.5 = 0.14",
    }
    for name, printed_value in inconsistent_rows.items():
        row = rows[name]
        assert row.value.kind is ValueKind.POINT
        assert row.admission.status.value == "admitted"
        assert row.value.point > Decimal("1")
        assert (
            FLAGGED_STRATUM_SOURCE_INTERNALLY_INCONSISTENT
            in flagged_strata(row.notices)
        )
        source_flags = [
            notice for notice in row.notices
            if notice.kind is NoticeKind.SOURCE_DISAGREEMENT
        ]
        assert len(source_flags) == 1
        assert source_flags[0].reason.startswith(
            "source_internally_inconsistent:"
        )
        assert printed_value in source_flags[0].reason
        assert (
            "log K = −2.61 + 2(1.24) + 2(0.14) = 0.15"
            in source_flags[0].reason
        )
        assert "= −5.37" in source_flags[0].reason

    extraction_method = migrate.load_yaml(EXTRACT)["extraction"]["method"]
    assert "reading precision for the chosen station" in extraction_method
    assert (
        "Position along an iso-activity contour is a station choice"
        in extraction_method
    )
    assert "each stored composition lies on its labelled contour" in extraction_method

    document = migrate.load_yaml(EXTRACT)
    assert document["experiments"][0]["method"] == "static_equilibrium"
    species = document["species"]
    silica = species["SiO2"]
    isolated_extract = tmp_path / EXTRACT.relative_to(ROOT)
    isolated_extract.parent.mkdir(parents=True)
    copyfile(EXTRACT, isolated_extract)
    assert load_extracts(tmp_path)[SOURCE_ID]["files"][0]["rows"] == 58
    legends = {
        record["locator"]["figure"]: record["values"]
        for record in silica["context"]
        if record["type"] == "figure_context"
    }
    assert legends["2"]["marker_temperatures"] == {
        "open circle": "1600",
        "open square": "1550",
        "open triangle": "1500",
    }
    assert legends["4"]["contour_labels_as_printed"][-7:] == [
        "0.10", "0.05", "0.025", "0.01", "0.003", "10^-3", "10^-4",
    ]
    assert legends["5"]["contour_labels_as_printed"][-7:] == [
        "0.10", "0.05", "0.025", "0.010", "0.005", "10^-3", "10^-4",
    ]
    assert legends["15"]["contour_labels_as_printed"] == [
        "1.0", "0.9", "0.8", "0.7", "0.6", "0.5", "0.4",
        "0.3", "0.2", "0.1", "0.05", "0.025", "0.01",
    ]
    assert legends["12"]["composition_ticks_as_printed"] == ["0.40", "0.50", "0.60"]
    contour_pins = {
        "fig4_sio2_0p90": ("(951.9, 620.4)", "composition_mol", "0.6847"),
        "fig5_sio2_0p90": ("(962.6, 581.9)", "composition_mol", "0.7166"),
        "fig15_sio2_0p9": ("(944.2, 595.1)", "composition_wt_pct", "68.78"),
    }
    for row in silica["observations"]:
        values = row["values"]
        figure = row["locator"].get("figure")
        if figure == "2":
            marker, _ = values["marker_as_printed"].split(", ")
            assert values["T_C"] == legends["2"]["marker_temperatures"][marker]
        if figure in ("4", "5", "15"):
            assert values["contour_label_as_printed"] in legends[figure]["contour_labels_as_printed"]
            assert "half arclength" in row["locator"]["note"]
        name = row["observation_id"].removeprefix(PREFIX)
        if name in contour_pins:
            pixel, composition_key, silica_amount = contour_pins[name]
            assert pixel in row["locator"]["note"]
            assert values[composition_key]["SiO2"] == silica_amount
    assert species["CaO"]["observations"][1]["values"]["activity_as_printed"] == "1.24"
    assert species["AlO1.5"]["observations"][1]["values"]["activity_as_printed"] == "0.14"


def test_rein_chipman_pin_rejects_mutated_contour_value(monkeypatch):
    original = migrate.load_yaml

    def wrong_figure_value(path):
        document = original(path)
        if path == EXTRACT:
            contour = next(
                row for row in document["species"]["SiO2"]["observations"]
                if row["observation_id"] == f"{PREFIX}fig4_sio2_0p90"
            )
            contour["values"]["activity"] = "0.80"
        return document

    monkeypatch.setattr(migrate, "load_yaml", wrong_figure_value)
    with pytest.raises(AssertionError, match="fig4_sio2_0p90"):
        _assert_render_pins(_probe_extract())


def test_rein_chipman_table_iv_pin_rejects_mutated_printed_log(monkeypatch):
    original = migrate.load_yaml

    def wrong_table_iv_value(path):
        document = original(path)
        if path == EXTRACT:
            observation = next(
                row
                for row in document["species"]["CaO"]["observations"]
                if row["observation_id"] == f"{PREFIX}table_iv_cao_b"
            )
            observation["values"]["activity"] = "1.25"
        return document

    monkeypatch.setattr(migrate, "load_yaml", wrong_table_iv_value)
    with pytest.raises(AssertionError, match="table_iv_cao_b"):
        _assert_render_pins(_probe_extract())
