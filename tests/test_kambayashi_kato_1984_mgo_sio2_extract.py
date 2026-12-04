"""Source pins and isolated migration for Kambayashi & Kato (1984)."""

from __future__ import annotations

import json
from collections import Counter
from decimal import Decimal

import pytest
import yaml

from simulator.battery.enums import (
    EvidenceClass,
    NoticeKind,
    Quantity,
    UncertaintyKind,
    ValueKind,
)
from simulator.battery.migrate import Migrator, REPO_ROOT
from tools.validate_literature_extracts import validate_extract_document


EXTRACT = REPO_ROOT / "data/literature/extracts/kambayashi-kato-1984-mgo-sio2-1973k.yaml"

TABLE1_RATIOS = (
    ("0.795", "27.33"), ("0.795", "26.90"), ("0.631", "27.17"),
    ("0.581", "24.11"), ("0.547", "20.27"), ("0.547", "20.42"),
    ("0.516", "14.08"), ("0.476", "8.49"), ("0.442", "3.85"),
    ("0.438", "3.80"), ("0.415", "2.79"), ("0.348", "2.79"),
    ("0.348", "2.77"), ("0.220", "0.0949"), ("0.220", "0.1000"),
)

TABLE2_ACTIVITIES = (
    ("0.795", "1", "0.107"), ("0.795", "1", "0.107"),
    ("0.631", "1", "0.107"), ("0.581", "0.975", "0.114"),
    ("0.547", "0.870", "0.128"), ("0.547", "0.870", "0.128"),
    ("0.516", "0.760", "0.152"), ("0.500", "0.684", "0.168"),
    ("0.476", "0.567", "0.203"), ("0.442", "0.394", "0.279"),
    ("0.438", "0.363", "0.292"), ("0.415", "0.313", "0.327"),
    ("0.348", "0.313", "0.327"), ("0.348", "0.313", "0.327"),
    ("0.220", "0.0335", "1"), ("0.220", "0.0335", "1"),
)


def _document() -> dict:
    return yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))


def test_tables_match_rendered_rows_and_migrate_all_typed_values_as_points() -> None:
    document = _document()
    assert validate_extract_document(
        document,
        expected_source_id=EXTRACT.stem,
        pre_policy_ids=set(),
        check_fidelity_match=True,
    ) == []

    migrator = Migrator(root=REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    assert not migrator.result.validation.hard_issues
    assert not migrator.result.registry_issues
    assert len(migrator.result.observations) == 77

    by_quantity = Counter()
    for formula, body in document["species"].items():
        for row in body["observations"]:
            q = Quantity(row["values"]["quantity"])
            by_quantity[q] += 1
            migrated = migrator.result.observations[f"{EXTRACT.stem}::{row['observation_id']}"]
            source_value = next(
                row["values"][field]
                for field in ("activity", "ion_intensity", "ion_intensity_ratio")
                if field in row["values"]
            )
            assert migrated.value.kind is ValueKind.POINT, row["observation_id"]
            assert migrated.value.point == Decimal(str(source_value))
            assert migrated.identity.species.formula == formula
            if formula == "SiO2" and q is Quantity.ACTIVITY:
                reference_state = migrated.identity.reference_state
                assert reference_state.is_value
                endmember = reference_state.value.endmember
                assert endmember.phase.value.value == "cr"
                assert endmember.polymorph.is_unknown
                assert endmember.polymorph.reason == "source does not state polymorph"
                assert row["standard_state"]["inferred"] is False
                note = row["standard_state"]["note"]
                assert (
                    "high cristobalite is inferred as the stable solid at 1973 K"
                    in note
                )
                assert "authors' Gibbs changes for reactions" in note
                assert "(5) and (6) as −(55.7 ± 0.5) and −(35.5 ± 0.5)" in note
                assert "JANAF values for those reactions are −60 and −33" in note
                assert "authors report −(9.1 ± 0.5)" in note
                assert "or −(1.1 ± 0.5)" in note
                assert "−25 kJ mol−1 is the JANAF value for reaction (1)" in note
                assert "JANAF Thermochemical Tables [5] and Supplement [6]" in note
            assert migrated.identity.temperature_K.is_value
            assert migrated.point_conditions is not None
            source_conditions = row["point_conditions"]
            assert source_conditions["total_pressure_Pa"]["state"] == {
                "tag": "unknown",
                "reason": "not_published",
            }
            assert "total_pressure_Pa" not in migrated.point_conditions
            assert set(source_conditions) - {"total_pressure_Pa"} <= set(
                migrated.point_conditions
            )
            for key, source_condition in source_conditions.items():
                if key == "total_pressure_Pa":
                    continue
                condition = migrated.point_conditions[key]
                assert condition.state.tag.value == source_condition["state"]["tag"]
                assert condition.locator is not None
            temperature = migrated.point_conditions["temperature_K"]
            assert temperature.state.is_value
            assert temperature.state.value == migrated.identity.temperature_K.value
    assert by_quantity == {
        Quantity.ION_INTENSITY: 30,
        Quantity.ION_INTENSITY_RATIO: 15,
        Quantity.ACTIVITY: 32,
    }

    activity_rows = [
        (formula, row)
        for formula, body in document["species"].items()
        for row in body["observations"]
        if row["values"]["quantity"] == "activity"
    ]
    assert len(activity_rows) == 32
    for _formula, row in activity_rows:
        assert row["uncertainty"] is None
        migrated = migrator.result.observations[
            f"{EXTRACT.stem}::{row['observation_id']}"
        ]
        assert migrated.evidence.class_.value is EvidenceClass.MEASURED_REDUCED
        assert migrated.uncertainty.kind is UncertaintyKind.NONE
        assert migrated.locator is not None
        assert migrated.locator.page == 6
        assert migrated.locator.published_page == 246
        assert migrated.locator.table == "2"
        assert row["locator"]["note"].startswith(
            "No numeric uncertainty is printed for the activity cell."
        )
        assert row["locator"]["note"] in migrated.locator.note

    from simulator.battery.score import (
        FLAGGED_STRATUM_OUT_OF_CERTIFIED_BAND,
        _is_bulk_not_liquid_composition,
        flagged_strata,
    )

    outside_rows = [
        row
        for _formula, row in activity_rows
        if row["values"]["composition_mole_fraction"]["SiO2"]
        in {"0.795", "0.631", "0.415", "0.348", "0.220"}
    ]
    assert len(outside_rows) == 16
    for row in outside_rows:
        migrated = migrator.result.observations[
            f"{EXTRACT.stem}::{row['observation_id']}"
        ]
        (notice,) = [
            notice
            for notice in migrated.notices
            if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        ]
        assert notice.band == "outside_published_liquid_phase_window"
        assert "x=0.426 to 0.606 at 1973 K" in notice.reason
        assert "PDF page 4, published page 244, PDF index 3" in notice.reason
        assert FLAGGED_STRATUM_OUT_OF_CERTIFIED_BAND in flagged_strata(
            migrated.notices
        )
        assert not _is_bulk_not_liquid_composition(migrated)
        assert migrated.value.kind is ValueKind.POINT
        assert migrated.value.point == Decimal(str(row["values"]["activity"]))

    footnote_a = [
        row
        for _formula, row in activity_rows
        if row["values"].get("x_SiO2_as_printed") == "0.547a"
    ]
    footnote_b = [
        row
        for _formula, row in activity_rows
        if row["values"].get("x_SiO2_as_printed") == "0.442b"
    ]
    assert len(footnote_a) == len(footnote_b) == 2
    assert all(
        "orifice diameter was about 0.2 mm" in row["locator"]["note"]
        for row in footnote_a
    )
    assert all("(Pt + Rh) alloy" in row["locator"]["note"] for row in footnote_b)
    assert all(
        "Gibbs–Duhem integration" in row["values"]["method_as_printed"]
        and not any(
            notice.kind is NoticeKind.COMPARISON_METHOD_CELL_CONSTANT_CANCELS
            for notice in migrator.result.observations[
                f"{EXTRACT.stem}::{row['observation_id']}"
            ].notices
        )
        for _formula, row in activity_rows
    )

    ion_rows = [
        (formula, row)
        for formula, body in document["species"].items()
        for row in body["observations"]
        if row["values"]["quantity"] != "activity"
    ]
    assert len(ion_rows) == 45
    for _formula, row in ion_rows:
        assert row["uncertainty"] is None
        migrated = migrator.result.observations[
            f"{EXTRACT.stem}::{row['observation_id']}"
        ]
        assert migrated.uncertainty.kind is UncertaintyKind.NONE
        assert migrated.locator is not None
        assert row["locator"]["note"] == (
            "No numeric uncertainty is printed for this ion-current or ratio cell."
        )
        assert row["locator"]["note"] in migrated.locator.note

    ratios = [
        (row["values"]["x_SiO2_as_printed"], row["values"]["ion_intensity_ratio"])
        for row in document["species"]["SiO"]["observations"]
        if row["values"]["quantity"] == "ion_intensity_ratio"
    ]
    assert sorted(ratios) == sorted(TABLE1_RATIOS)

    activities = []
    for formula in ("SiO2", "MgO"):
        for row in document["species"][formula]["observations"]:
            composition = row["values"]["composition_mole_fraction"]
            activities.append(
                (
                    composition["SiO2"],
                    row["values"]["activity"] if formula == "SiO2" else None,
                    row["values"]["activity"] if formula == "MgO" else None,
                    row["observation_id"],
                )
            )
    grouped = {}
    for x, si, mg, obs_id in activities:
        row_number = obs_id.rsplit("_r", 1)[1][:2]
        grouped.setdefault((x, row_number), {})
        grouped[(x, row_number)]["SiO2" if si is not None else "MgO"] = si if si is not None else mg
    assert sorted((x, pair.get("SiO2"), pair.get("MgO")) for (x, _), pair in grouped.items()) == sorted(TABLE2_ACTIVITIES)

    assert all(
        row["point_conditions"]["temperature_K"]["state"]["value"] == "1973"
        for formula in ("SiO", "Mg", "SiO2", "MgO")
        for row in document["species"][formula]["observations"]
    )

    x_0795 = next(
        observation
        for observation in migrator.result.observations.values()
        if observation.source_id == EXTRACT.stem
        and observation.identity.species.formula == "MgO"
        and observation.identity.composition.is_value
        and observation.identity.composition.value.as_map()["SiO2"]
        == Decimal("0.795")
    )
    composition = x_0795.identity.composition.value.as_map()
    assert composition["SiO2"] == Decimal("0.795")
    assert composition["MgO"] == Decimal("0.205")
    point_composition = x_0795.point_conditions["composition"]
    assert point_composition.state.is_value
    assert point_composition.state.value.as_map() == composition
    assert point_composition.locator is not None

    x_0220_rows = [
        row
        for body in document["species"].values()
        for row in body["observations"]
        if row["values"].get("composition_mole_fraction", {}).get("SiO2") == "0.220"
    ]
    assert len(x_0220_rows) == 4
    for row in x_0220_rows:
        assert row["values"]["phase_assemblage_as_printed"] == "MgO(s) + Mg2SiO4(s)"
        migrated = migrator.result.observations[f"{EXTRACT.stem}::{row['observation_id']}"]
        phase = migrated.point_conditions["phase_assemblage"]
        assert phase.state.value == "MgO(s) + Mg2SiO4(s)"
        assert phase.locator is not None

    x_0220_context_rows = [
        row
        for body in document["species"].values()
        for context in body["context"]
        for row in context.get("values", {}).get("rows", [])
        if row.get("x_SiO2_as_printed") == "0.220"
        and "phase_assemblage_as_printed" in row
    ]
    assert len(x_0220_context_rows) == 2
    assert all(
        row["phase_assemblage_as_printed"] == "MgO(s) + Mg2SiO4(s)"
        for row in x_0220_context_rows
    )


def test_figure_values_are_deferred_and_table2_blank_cell_stays_blank() -> None:
    document = _document()
    figures = [
        row for row in document["species"]["SiO2"]["context"]
        if row.get("type") == "figure_record"
    ]
    assert {row["locator"]["figure"] for row in figures} == {"1", "2", "3", "4", "5", "6"}
    assert all(
        row["values"]["digitisation"] == "deferred to a figure pass"
        and row["values"]["marker_count_per_series"]
        for row in figures
    )
    ratios = next(
        row for row in document["species"]["SiO2"]["context"]
        if row["observation_id"] == "kambayashi_1984_table2_activity_current_ratio_schema_gap"
    )
    assert len(ratios["values"]["rows"]) == 16
    assert ratios["values"]["rows"][7]["activity_current_ratio_as_printed"] is None


def test_legacy_ratio_only_method_mutation_breaks_the_migration_contract(monkeypatch) -> None:
    import simulator.battery.migrate as migrate_module

    original = migrate_module._provenance_from_extract

    def legacy_ratio_only_method(obs, values, inherited, *, quantity):
        method = str(values.get("method_as_printed") or "")
        if "Gibbs–Duhem integration" in method:
            values = {**values, "method_as_printed": "measured ion-current ratio"}
        if values.get("method_as_printed") == "measured ion-current ratio":
            return original(
                {},
                {"method_as_printed": "ion-current comparison"},
                inherited,
                quantity=quantity,
            )
        return original(obs, values, inherited, quantity=quantity)

    monkeypatch.setattr(
        migrate_module, "_provenance_from_extract", legacy_ratio_only_method
    )
    migrator = Migrator(root=REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    comparison_rows = [
        observation
        for observation in migrator.result.observations.values()
        if observation.source_id == EXTRACT.stem
        and any(
            notice.kind is NoticeKind.COMPARISON_METHOD_CELL_CONSTANT_CANCELS
            for notice in observation.notices
        )
    ]
    assert len(comparison_rows) == 32

    with pytest.raises(AssertionError):
        assert not comparison_rows


@pytest.mark.parametrize(
    "source_name",
    (
        "kems-055-kambayashi-1983.yaml",
        "kambayashi-kato-1984-mgo-sio2-1973k.yaml",
    ),
)
def test_unnamed_silica_reference_uses_janaf_owner_after_migration(source_name: str) -> None:
    from simulator.battery.enums import Engine, Phase, Polymorph
    from simulator.battery.score import (
        REFERENCE_POLYMORPH_INFERRED_REASON,
        fusion_comparison_reference,
    )

    extract = EXTRACT.with_name(source_name)
    migrator = Migrator(root=REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(extract)
    migrator.finalize()
    rows = [
        row
        for row in migrator.result.observations.values()
        if row.source_id == extract.stem
        and row.identity.species.formula == "SiO2"
        and row.identity.quantity.value is Quantity.ACTIVITY
    ]
    assert rows
    for row in rows:
        assert row.identity.reference_state.value.endmember.polymorph.is_unknown
        scored = fusion_comparison_reference(row, engine=Engine.OPENIMCC)
        notice = next(
            notice
            for notice in scored.notices
            if notice.reason.startswith(
                f"{REFERENCE_POLYMORPH_INFERRED_REASON}:"
            )
        )
        inference = json.loads(notice.reason.split(":", 1)[1])
        assert inference["phase"] == Polymorph.CRISTOBALITE_HIGH.value
        assert scored.identity.reference_state.value.endmember.phase.value is Phase.L
        assert scored.value.point != row.value.point
