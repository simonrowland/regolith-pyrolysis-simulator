"""F4 R-ord: durable ids key on content, not encounter ordinals."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from simulator.battery.stable_ids import (
    cao_raw_pca_id,
    phase_window_suffix,
    series_point_id,
    tabulated_cell_suffix,
    temperature_token,
)


def test_phase_window_suffix_stable_under_index_reorder() -> None:
    a = phase_window_suffix("cp", lower_K=Decimal("100"), upper_K=Decimal("500"))
    b = phase_window_suffix("cp", lower_K=Decimal("100"), upper_K=Decimal("500"))
    assert a == b
    assert "segment-" not in a
    assert a == "cp:phase-window:T=100..500"


def test_tabulated_cell_suffix_drops_row_ordinal() -> None:
    suffix = tabulated_cell_suffix(
        "S",
        temperature="298.15",
        column="entropy",
        basis="shared",
        name="Silver",
    )
    assert "row=" not in suffix
    assert suffix == "S:shared:T=298.15:col=entropy:name=silver"


def test_series_point_id_uses_temperature_not_index() -> None:
    first = series_point_id("parent", temperature=Decimal("1200"))
    # Reordered encounter with same T keeps the id.
    second = series_point_id("parent", temperature=Decimal("1200"))
    assert first == second == "parent::T=1200"
    assert "::point:" not in first


def test_oxygen_field_fanout_uses_field_name() -> None:
    a = series_point_id("yield", field="mass_yield_percent")
    b = series_point_id("yield", field="fraction_of_feedstock_oxygen_percent")
    assert a != b
    assert a == "yield::field:mass_yield_percent"


def test_cao_raw_pca_uses_temperature() -> None:
    assert cao_raw_pca_id(temperature=Decimal("1700")) == "cao_raw_pCa:T=1700"


def test_mutation_temperature_token_drives_series_point_id(monkeypatch) -> None:
    import simulator.battery.stable_ids as stable_ids

    monkeypatch.setattr(stable_ids, "temperature_token", lambda _v: "MUTATED")
    assert series_point_id("parent", temperature=1) == "parent::T=MUTATED"


def test_janaf_segment_id_stable_when_boundary_list_reordered() -> None:
    """Same T-bounds mint the same id regardless of segment.index."""
    from simulator.battery.stable_ids import phase_window_suffix
    from decimal import Decimal

    left = phase_window_suffix("cp", lower_K=None, upper_K=Decimal("458.000"))
    right = phase_window_suffix("cp", lower_K=None, upper_K=Decimal("458.000"))
    assert left == right
    assert "segment-0" not in left


def test_migrate_oxygen_fanout_uses_field_not_index() -> None:
    from simulator.battery.stable_ids import series_point_id

    # Encounter order of fields must not change the sibling ids.
    fields = ("fraction_of_feedstock_oxygen_percent", "mass_yield_percent")
    ids_a = [series_point_id("yield", field=f) for f in fields]
    ids_b = [series_point_id("yield", field=f) for f in reversed(fields)]
    assert set(ids_a) == set(ids_b)


def test_series_row_extra_distinguishes_same_T_rows() -> None:
    from simulator.battery.stable_ids import series_point_id, series_row_extra

    a = {"run": "V 66", "T_K": 1671, "MgO_wt_pct": 18.2, "log_fO2": -9.64}
    b = {"run": "V 66", "T_K": 1671, "MgO_wt_pct": 22.0, "log_fO2": -9.64}
    c = {"run": "V 65", "T_K": 1671, "MgO_wt_pct": 27.3, "log_fO2": -9.66}
    ea, eb, ec = series_row_extra(a), series_row_extra(b), series_row_extra(c)
    assert ea != eb != ec
    assert "row=v-66" in ea and "h=" in ea
    ids = {
        series_point_id("parent", temperature=1671, extra=ea),
        series_point_id("parent", temperature=1671, extra=eb),
        series_point_id("parent", temperature=1671, extra=ec),
    }
    assert len(ids) == 3
    assert all("T=1671" in i for i in ids)
    assert all("::point:" not in i for i in ids)


def test_series_row_extra_ignores_derived_from() -> None:
    from simulator.battery.stable_ids import series_row_extra

    row = {"run": "AD eutectic", "T_C": "1400", "gamma": "1.367"}
    linked = {**row, "derived_from": ["oneill_2002_table4_xfeo_ad_eutectic"]}
    assert series_row_extra(linked) == series_row_extra(row)
    assert series_row_extra(linked, include_locator=False) == series_row_extra(
        row, include_locator=False
    )


def test_assay_scope_is_not_a_printed_row_coordinate() -> None:
    from simulator.battery.stable_ids import series_row_extra

    row = {"sample": "SC13", "T_C": "1800", "CaO_wt_pct": "2.5"}
    scope = {"scope": "bulk_sample", "locator": {"page": 3, "pdf_page_index": 2},
             "basis": "Average across sample"}
    assert series_row_extra({**row, "assay_scope": scope}) == series_row_extra(row)


def test_series_row_extra_preserves_species_annotation_identity() -> None:
    from simulator.battery.stable_ids import series_row_extra

    row = {"sample": "FeTiO3", "T_C": 700.0, "mass_loss_pct": 37.0}
    explicit = {**row, "species_as_printed": "FeTiO3"}
    different = {**row, "species_as_printed": "FeO"}

    assert series_row_extra(explicit) == series_row_extra(row)
    assert series_row_extra(different) != series_row_extra(row)


def test_series_row_extra_ignores_duplicate_of_link() -> None:
    from simulator.battery.stable_ids import series_row_extra

    row = {
        "row_as_printed": "9",
        "T_K": "1173",
        "activity": "4.67e-11",
        "composition_mol": {"Na2O": "0.329", "SiO2": "0.671"},
    }
    linked = {
        **row,
        "duplicate_of_observation_id": "primary::printed-row-9",
    }

    assert series_row_extra(linked) == series_row_extra(row)
    assert series_row_extra(linked, include_locator=False) == series_row_extra(
        row, include_locator=False
    )


def test_series_row_extra_ignores_source_cited_point_annotations() -> None:
    from simulator.battery.stable_ids import series_point_id, series_row_extra

    row = {
        "T_K": 1300.0,
        "p_atm": 8.50e-09,
        "p_Pa": 8.61e-04,
        "run": "12022",
    }
    annotated = {
        **row,
        "sample": "12022",
        "admission_status": "admitted",
        "composition_from_sample_catalog": True,
        "composition_source_kind": "published_same_sample_bulk_analysis",
        "composition_source_observation_id": "smales_12022_bulk",
        "composition_basis": "same_sample_catalog",
        "printed_composition": {"Na2O": 0.36, "K2O": 0.068},
        "printed_composition_source": "De Maria et al. 1971, p. 1369",
        "printed_composition_source_locator": {"published_page": 1369},
        "composition_source": "Smales et al. 1971, p. 1254",
        "composition_source_locator": {"published_page": 1254},
        "sample_oxide_composition_wt_pct": {
            "Na2O": 0.36,
            "K2O": 0.068,
        },
        "point_conditions": {
            "run_id": {
                "state": {
                    "tag": "value",
                    "value": "demaria-1973:12022:T1300",
                }
            },
            "fO2_log": {
                "state": {
                    "tag": "unknown",
                    "reason": "oxygen_condition_not_stated_for_table1_point",
                }
            },
            "phase_evidence": {
                "source_id": "green-1971-apollo12-basalt-petrology",
                "observation_id": "green1971_12022_liquidus_figure_read",
            },
        },
    }

    assert series_row_extra(annotated) == series_row_extra(row)
    assert series_row_extra(annotated, include_locator=False) == series_row_extra(
        row, include_locator=False
    )
    annotated_id = series_point_id(
        "demaria-table1",
        temperature=row["T_K"],
        extra=series_row_extra(annotated),
    )
    bare_id = series_point_id(
        "demaria-table1", temperature=row["T_K"], extra=series_row_extra(row)
    )
    assert annotated_id == bare_id

    measured_fugacity = {
        **row,
        "point_conditions": {
            "fO2_log": {"state": {"tag": "value", "value": -9.0}}
        },
    }
    other_fugacity = {
        **row,
        "point_conditions": {
            "fO2_log": {"state": {"tag": "value", "value": -10.0}}
        },
    }
    assert series_row_extra(measured_fugacity) != series_row_extra(other_fugacity)
    unrelated_unknown_fugacity = {
        **row,
        "point_conditions": {
            "fO2_log": {
                "state": {
                    "tag": "unknown",
                    "reason": "Table 1 does not report the sample oxygen fugacity.",
                }
            }
        },
    }
    assert series_row_extra(unrelated_unknown_fugacity) != series_row_extra(row)

    unrelated_run_unknown_fugacity = {
        **row,
        "point_conditions": {
            "run_id": {
                "state": {"tag": "value", "value": "other-source:run-1"}
            },
            "fO2_log": {
                "state": {
                    "tag": "unknown",
                    "reason": "source_does_not_report_fugacity",
                }
            },
        },
    }
    assert series_row_extra(unrelated_run_unknown_fugacity) != series_row_extra(row)

    unrelated_composition_annotation = {
        **row,
        "sample_oxide_composition_wt_pct": {"Na2O": 0.23},
    }
    assert series_row_extra(unrelated_composition_annotation) != series_row_extra(row)


def test_non_demaria_empty_point_conditions_remain_in_stable_id_hash() -> None:
    from simulator.battery.stable_ids import series_row_extra

    row = {"run": "sample-7", "T_K": 1300, "p_atm": "1.2e-8"}
    with_empty_conditions = {**row, "point_conditions": {}}

    assert series_row_extra(with_empty_conditions) != series_row_extra(row)


def test_series_row_extra_uses_sample_and_content_fingerprint() -> None:
    from simulator.battery.stable_ids import series_point_id, series_row_extra

    a = {
        "sample": "R3-20",
        "T_C": 1600.0,
        "time_min": 2400.0,
        "composition_wt_pct": {"MgO": 6.43},
    }
    b = {
        "sample": "R3-21",
        "T_C": 1600.0,
        "time_min": 2400.0,
        "composition_wt_pct": {"MgO": 9.44},
    }
    ea, eb = series_row_extra(a), series_row_extra(b)
    assert ea != eb
    assert "row=r3-20" in ea and "h=" in ea
    ids = {
        series_point_id("parent", temperature=2173.15, extra=ea),
        series_point_id("parent", temperature=2173.15, extra=eb),
    }
    assert len(ids) == 2
