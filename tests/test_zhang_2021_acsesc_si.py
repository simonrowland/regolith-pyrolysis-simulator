from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pytest
import yaml

from simulator.battery import migrate as migrate_module
from simulator.battery.enums import Quantity
from simulator.battery.migrate import Migrator
from simulator.battery.records import ApproxPressure, BandBasis

EXTRACT = (
    Path(__file__).resolve().parents[1]
    / "data/literature/extracts/zhang-2021-acsesc-si.yaml"
)
ZHANG_TIME_MIN_AND_SECONDS = {
    "Bas1400C0m1": (0, 0),
    "Bas1400C0m2": (0, 0),
    "Bas1400C15m": (15, 900),
    "Bas1400C30m": (30, 1800),
    "Bas1400C60m": (60, 3600),
    "Bas1400C90m": (90, 5400),
    "Bas1200C0h1": (0, 0),
    "Bas1200C0h2": (0, 0),
    "Bas1200C1h": (55, 3300),
    "Bas1200C4h": (235, 14100),
    "Bas1200C10h": (595, 35700),
    "Bas1200C40h": (2395, 143700),
}
ZHANG_INITIAL_MASS_MG_AND_AREA_MM2 = {
    "Bas1400C15m": (56.5, 30.8),
    "Bas1400C30m": ("59", 31.0),
    "Bas1400C60m": (40.9, 27.6),
    "Bas1400C90m": (25.9, 23.4),
    "Bas1200C1h": (45.4, 30.2),
    "Bas1200C4h": (45.7, 26.3),
    "Bas1200C10h": (69.2, 30.8),
    "Bas1200C40h": (34.3, 19.1),
}
ZHANG_ALPHA_POINT_PINS = {
    "Na": {
        "Bas1400C": (1673.15, 0.14, "0.14 ± 0.03"),
        "Bas1200C": (1473.15, 0.08, "0.08 ± 0.02"),
    },
    "K": {
        "Bas1400C": (1673.15, 0.13, "0.13 ± 0.1"),
        "Bas1200C": (1473.15, 0.05, "0.05 ± 0.02"),
    },
    "Rb": {
        "Bas1400C": (1673.15, 0.17, "0.17 ± 0.05"),
        "Bas1200C": (1473.15, 0.07, "0.07 ± 0.02"),
    },
}
ZHANG_SI_SOURCE_SHA256 = "c0499ea7d6b5bae37e72b81f5474c9e00a8c159855086fff9847e582dbd95d7b"
ZHANG_MAIN_SOURCE_SHA256 = "c25927f3cebace1ff65afd7d20ad17bbbf1b9d0ecf37a6ce916449688b4f251e"


def _assert_source_pins(doc: dict) -> None:
    observations = doc["species"]["unknown"]["observations"]
    by_id = {row["observation_id"]: row for row in observations}
    weights = by_id["zhang_si_table_s1_published_weights"]["values"]["runs"]
    weights_by_sample = {row["sample"]: row for row in weights}
    compositions = [row for row in observations if "residue_composition" in row["observation_id"]]
    mass_loss = [row for row in observations if row["observation_id"].endswith("_mass_loss")]

    for formula, temperatures in ZHANG_ALPHA_POINT_PINS.items():
        context = doc["species"][formula]["context"]
        by_id = {row["observation_id"]: row for row in context}
        for sample, (temperature_K, alpha, quote) in temperatures.items():
            lower_sample = sample.lower()
            row = by_id[f"zhang_2021_table4_{lower_sample}_{formula.lower()}_alpha"]
            form = row["values"]["alpha_form"]
            assert row["type"] == "best_fit_model_context"
            assert row["quote"] == quote
            assert row["applies_to_experiments"] == ["zhang_si_vacuum_free_evaporation"]
            assert row["units"] == "dimensionless"
            assert form["type"] == "point"
            assert form["temperature_K"] == temperature_K
            assert form["alpha"] == alpha
            assert row["locator"]["source_path"] == (
                "raw/kems-006-zhang-2021/kems-006-zhang-2021.pdf"
            )
            assert row["locator"]["page"] == 74
            assert row["locator"]["table"] == "4"
            assert row["locator"]["row"] == sample
            assert row["locator"]["column"] == f"γ{formula}"

    assert len(weights) == 12
    assert len(compositions) == 12
    assert len(mass_loss) == 12
    assert [pin["locator"]["source_sha256"] for pin in doc["fidelity_samples"]] == [
        ZHANG_SI_SOURCE_SHA256,
        ZHANG_MAIN_SOURCE_SHA256,
        ZHANG_MAIN_SOURCE_SHA256,
        ZHANG_SI_SOURCE_SHA256,
        ZHANG_MAIN_SOURCE_SHA256,
    ]
    assert doc["fidelity_samples"][3]["value"] == 32.4
    assert doc["fidelity_samples"][4]["value"] == 15
    assert {row["values"]["sample"] for row in mass_loss} == set(
        ZHANG_TIME_MIN_AND_SECONDS
    )
    assert weights[0]["mass_before_mg"] == 40.4  # SI Table S1, PDF p. 9
    assert weights[2]["mass_after_mg"] == 54.3  # SI Table S1, PDF p. 9
    comp_by_id = {row["observation_id"]: row for row in compositions}
    assert comp_by_id["zhang_2021_table1_bas1400c15m_residue_composition"]["values"]["printed_residue_oxide_wt_pct"]["composition_wt_pct"]["Na2O"] == 0.66  # Table 1, PDF p. 71
    assert comp_by_id["zhang_2021_table1_bas1200c40h_residue_composition"]["values"]["printed_residue_oxide_wt_pct"]["composition_wt_pct"]["Rb2O"] == 0.67  # Table 1, PDF p. 71
    assert comp_by_id["zhang_2021_table1_bas1400c90m_residue_composition"]["values"]["printed_residue_oxide_wt_pct"]["composition_wt_pct"]["Na2O"] == "b.d.l."
    assert doc["scope_assessment"]["note"].count("608 individual EPMA spot analyses") == 1
    assert "S2–S9: 488; S10: 67; S11: 53" in doc["scope_assessment"]["note"]
    for row in compositions:
        sample = row["values"]["sample"]
        minutes, expected_duration_s = ZHANG_TIME_MIN_AND_SECONDS[sample]
        duration = row["point_conditions"]["duration_s"]
        assert duration["state"]["value"] == {
            "kind": "point",
            "point": str(expected_duration_s),
        }
        assert duration["locator"]["source_path"] == (
            "raw/kems-006-zhang-2021/kems-006-zhang-2021.pdf"
        )
        assert duration["locator"]["source_sha256"] == ZHANG_MAIN_SOURCE_SHA256
        assert duration["locator"]["page"] == 71
        assert duration["locator"]["pdf_page_index"] == 70
        assert duration["locator"]["table"] == "1"
        assert duration["locator"]["row"] == sample
        assert duration["locator"]["column"] == "Time (min.)"
        assert duration["locator"]["note"] == (
            f"Printed Table 1 time = {minutes} min.; stored in seconds"
        )
        assert "composition_wt_pct" not in row["values"]
        assert "total_pressure_Pa" not in row["values"]
        assert row["point_conditions"]["total_pressure_Pa"]["state"]["value"] == {
            "kind": "bound",
            "bound_operator": "<",
            "bound_value": "0.0001",
        }
        assert row["point_conditions"]["total_pressure_Pa"]["locator"]["page"] == 74
        assert row["point_conditions"]["fO2_Pa"]["locator"]["page"] == 8
        assert row["quench_state"]["locator"]["page"] == 9
    assert doc["scope_assessment"]["measured_reduced_bulk_mass_loss_points"] == 12
    for row in mass_loss:
        sample = row["values"]["sample"]
        minutes, expected_duration_s = ZHANG_TIME_MIN_AND_SECONDS[sample]
        conditions = row["point_conditions"]
        assert conditions["fO2_Pa"]["state"]["tag"] == "unknown"
        assert conditions["total_pressure_Pa"]["state"]["value"]["point"] == "0.0001"
        assert conditions["total_pressure_Pa"]["state"]["value"]["approximate"] is True
        assert conditions["total_pressure_Pa"]["locator"]["page"] == 8
        assert row["values"]["duration_min_as_published"] == minutes
        duration = conditions["duration_s"]
        assert duration["state"]["value"]["point"] == str(expected_duration_s)
        assert duration["locator"]["page"] == 71
        assert duration["locator"]["table"] == "1"
        assert duration["locator"]["note"] == (
            f"row={sample}; Time min. = {minutes}"
        )
        if minutes > 0:
            weight = weights_by_sample[sample]
            before = Decimal(str(weight["mass_before_mg"]))
            after = Decimal(str(weight["mass_after_mg"]))
            observed_percent = Decimal(str(row["values"]["mass_loss_wt_pct"]))
            derived_percent = Decimal(100) * (before - after) / before
            assert abs(derived_percent - observed_percent) < Decimal("0.0005")
            mass_mg, area_mm2 = ZHANG_INITIAL_MASS_MG_AND_AREA_MM2[sample]
            for key, value, printed_header in (
                ("sample_mass_mg", mass_mg, "Weight Before Exp. (mg)"),
                ("exposed_area_mm2", area_mm2, "Surface Before Exp. (mm²)"),
            ):
                condition = conditions[key]
                assert condition["state"] == {"tag": "value", "value": value}
                assert condition["locator"]["page"] == 9
                assert condition["locator"]["table"] == "S1"
                assert condition["locator"]["note"] == (
                    f"row={sample}; {printed_header}"
                )
            notice = next(
                item
                for item in row["notices"]
                if item["kind"] == "engine_model_caveat"
            )
            assert notice["affected_quantities"] == ["mass_loss_fraction"]
            assert "zero-time run compositions" in notice["reason"]
            assert notice["origin"] == row["observation_id"]
        else:
            assert "sample_mass_mg" not in conditions
            assert "exposed_area_mm2" not in conditions


def test_zhang_si_render_pins_rows_and_rejects_value_mutation() -> None:
    doc = yaml.safe_load(EXTRACT.read_text())
    _assert_source_pins(doc)

    mutated = deepcopy(doc)
    mutated["species"]["unknown"]["observations"][0]["values"]["runs"][0]["mass_before_mg"] = 40.5
    with pytest.raises(AssertionError):
        _assert_source_pins(mutated)

    mutated_duration = deepcopy(doc)
    residue = next(
        row
        for row in mutated_duration["species"]["unknown"]["observations"]
        if row["observation_id"]
        == "zhang_2021_table1_bas1400c15m_residue_composition"
    )
    residue["point_conditions"]["duration_s"]["state"]["value"]["point"] = "901"
    with pytest.raises(AssertionError):
        _assert_source_pins(mutated_duration)


def _assert_zhang_residue_components(result, source_doc: dict) -> dict[str, list]:
    source_id = "zhang-2021-acsesc-si"
    source_rows = [
        row
        for row in source_doc["species"]["unknown"]["observations"]
        if "residue_composition" in row["observation_id"]
    ]
    residue_rows = [
        observation
        for observation in result.observations.values()
        if observation.source_id == source_id
        and observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    ]
    assert len(source_rows) == 12
    assert len(residue_rows) == 106

    mass_loss_by_id = {
        observation.observation_id.rsplit("::", 1)[-1]: observation
        for observation in result.observations.values()
        if observation.source_id == source_id
        and observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.MASS_LOSS_FRACTION
    }
    by_parent: dict[str, list] = {}
    for source_row in source_rows:
        parent_id = source_row["observation_id"]
        children = [
            row
            for row in residue_rows
            if row.observation_id.startswith(f"{source_id}::{parent_id}::")
        ]
        printed = source_row["values"]["printed_residue_oxide_wt_pct"][
            "composition_wt_pct"
        ]
        expected: dict[str, Decimal] = {}
        for oxide, raw_amount in printed.items():
            try:
                amount = Decimal(str(raw_amount))
            except (InvalidOperation, ValueError):
                continue
            expected[oxide] = amount
        actual = {
            row.identity.species.formula: row.value.point
            for row in children
            if row.value.kind.value == "point"
        }
        assert actual == expected
        assert len(children) == len(expected)

        sample = source_row["values"]["sample"]
        input_row = mass_loss_by_id[
            f"zhang_si_table_s1_{sample.lower()}_mass_loss"
        ]
        assert input_row.identity.composition is not None
        assert input_row.identity.composition.is_value
        temperature_C = Decimal(str(source_row["values"]["T_C"]))
        for child in children:
            assert child.identity.temperature_K.is_value
            assert child.identity.composition == input_row.identity.composition
            assert child.point_conditions is not None
            temperature = child.point_conditions["temperature_K"]
            assert temperature.state.is_value
            assert child.identity.temperature_K == temperature.state
            source_temperature = child.point_conditions["temperature_C"]
            assert source_temperature.state.is_value
            assert source_temperature.state.value == temperature_C
            assert source_temperature.locator is not None
            assert source_temperature.locator.page == 71
        _minutes, expected_duration_s = ZHANG_TIME_MIN_AND_SECONDS[sample]
        duration = child.point_conditions["duration_s"]
        assert duration.state.is_value
        assert duration.state.value.kind.value == "point"
        assert duration.state.value.point == Decimal(str(expected_duration_s))
        assert duration.locator is not None
        assert duration.locator.page == 71
        assert duration.locator.table == "1"
        assert duration.locator.row == sample
        by_parent[parent_id] = children

    return by_parent


def test_zhang_si_migrates_percent_and_keeps_unprinted_fo2_unknown() -> None:
    root = EXTRACT.parents[3]
    migrator = Migrator(root)
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()

    rows = {
        observation.observation_id.rsplit("::", 1)[-1]: observation
        for observation in migrator.result.observations.values()
        if observation.source_id == "zhang-2021-acsesc-si"
    }
    source_doc = yaml.safe_load(EXTRACT.read_text())
    assert rows["zhang_si_table_s1_bas1400c0m1_mass_loss"].value.point == Decimal("0.00495")
    assert rows["zhang_si_table_s1_bas1400c15m_mass_loss"].value.point == Decimal("0.03894")
    assert rows["zhang_si_table_s1_bas1200c40h_mass_loss"].value.point == Decimal("0.05539")
    assert len([key for key in rows if key.endswith("_mass_loss")]) == 12
    residue_by_parent = _assert_zhang_residue_components(
        migrator.result, source_doc
    )

    for key in (
        "zhang_si_table_s1_bas1400c15m_mass_loss",
        "zhang_si_table_s1_bas1400c60m_mass_loss",
        "zhang_si_table_s1_bas1200c10h_mass_loss",
    ):
        identity = rows[key].identity
        assert identity.temperature_K.is_value
        assert identity.composition.is_value
        # About 10^-6 mbar is an approximate print. Identity carries the band
        # around 0.0001 Pa. The measured mass-loss fraction itself stays exact.
        pressure = identity.total_pressure_Pa
        assert pressure is not None and pressure.is_value
        assert isinstance(pressure.value, ApproxPressure)
        assert pressure.value.point == Decimal("0.0001")
        assert (
            pressure.value.band_basis is BandBasis.HALF_DECADE_ORDER_OF_MAGNITUDE
        )
        assert identity.fO2_Pa.is_unknown

    residue = residue_by_parent[
        "zhang_2021_table1_bas1400c60m_residue_composition"
    ][0]
    assert residue.identity.total_pressure_Pa.is_unknown
    pressure_bound = residue.point_conditions["total_pressure_Pa"].state.value
    assert pressure_bound.kind.value == "bound"
    assert pressure_bound.bound_operator == "<"
    assert pressure_bound.bound_value == Decimal("0.0001")
    assert residue.identity.composition.is_value
    assert residue.identity.composition == rows[
        "zhang_si_table_s1_bas1400c60m_mass_loss"
    ].identity.composition
    assert residue.identity.composition.value.as_map()["Na2O"] > Decimal("0.001")

    from simulator.battery.residue import _duration_seconds_with_source

    for sample, (_minutes, expected_duration_s) in ZHANG_TIME_MIN_AND_SECONDS.items():
        row = rows[f"zhang_si_table_s1_{sample.lower()}_mass_loss"]
        assert row.identity.temperature_K.is_value
        assert row.point_conditions is not None
        temperature = row.point_conditions["temperature_C"]
        assert temperature.state.is_value
        assert temperature.locator is not None
        assert temperature.locator.page == 71
        duration_s, duration_source = _duration_seconds_with_source(
            migrator.result.experiments[row.experiment_id], row
        )
        assert duration_s == float(expected_duration_s)
        assert duration_source.startswith("point_conditions.duration_s")
        assert "page=71" in duration_source
        assert "table=1" in duration_source
        assert f"row={sample}" in duration_source
        if expected_duration_s > 0:
            experiment = migrator.result.experiments[row.experiment_id]
            assert experiment.method.is_value
            assert experiment.method.value.value == "langmuir_free_evaporation"
            assert experiment.pressure_environment.sweep_gas.state.is_not_applicable
            regime_class = experiment.pressure_environment.regime.regime_class
            assert regime_class.is_unknown
            assert regime_class.reason == "regime_class_not_stated_in_source"
            pressure = experiment.pressure_environment.total_pressure_Pa
            assert pressure.state.is_value
            assert pressure.state.value.kind.value == "point"
            assert pressure.state.value.point == Decimal("0.0001")
            assert pressure.state.value.approximate is True
            assert pressure.locator is not None
            assert pressure.locator.page == 8
            assert pressure.locator.line_range == "207-209"
            assert pressure.locator.source_path == (
                "raw/kems-006-zhang-2021/kems-006-zhang-2021.pdf"
            )
            assert pressure.locator.note == (
                "After loading the sample into the furnace, the furnace was "
                "pumped down to about 10^-6 mbar."
            )
            assert experiment.locator is not None
            assert experiment.locator.page == 13
            assert experiment.locator.line_range == "333-334"
            assert experiment.locator.source_path == (
                "raw/kems-006-zhang-2021/kems-006-zhang-2021.pdf"
            )
            assert row.identity.total_pressure_Pa.is_value
            assert row.identity.total_pressure_Pa.value.point == Decimal("0.0001")
            assert row.identity.composition.is_value
            assert row.identity.species.phase.value.value == "l"
            mass_mg, area_mm2 = ZHANG_INITIAL_MASS_MG_AND_AREA_MM2[sample]
            for key, value, printed_header in (
                ("sample_mass_mg", mass_mg, "Weight Before Exp. (mg)"),
                ("exposed_area_mm2", area_mm2, "Surface Before Exp. (mm²)"),
            ):
                condition = row.point_conditions[key]
                assert condition.state.value == Decimal(str(value))
                assert condition.locator is not None
                assert condition.locator.page == 9
                assert condition.locator.table == "S1"
                assert condition.locator.note == (
                    f"row={sample}; {printed_header}"
                )
            assert any(
                notice.kind.value == "engine_model_caveat"
                and "zero-time run compositions" in notice.reason
                for notice in row.notices
            )

    from simulator.battery.residue import _mass_loss_sourced_alphas

    experiment_1400 = migrator.result.experiments[
        rows["zhang_si_table_s1_bas1400c15m_mass_loss"].experiment_id
    ]
    experiment_1200 = migrator.result.experiments[
        rows["zhang_si_table_s1_bas1200c1h_mass_loss"].experiment_id
    ]
    assert _mass_loss_sourced_alphas(experiment_1400, source_doc, 1673.15)["Na"]["alpha"] == 0.14
    assert _mass_loss_sourced_alphas(experiment_1200, source_doc, 1473.15)["Na"]["alpha"] == 0.08
    assert "Na" not in _mass_loss_sourced_alphas(experiment_1200, source_doc, 1600.0)


def test_zhang_residue_mapping_mutation_probe() -> None:
    root = EXTRACT.parents[3]
    source_doc = yaml.safe_load(EXTRACT.read_text())
    migrator = Migrator(root)

    def preserve_old_unmapped_shape(values, _locator, _point_conditions):
        return None

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            migrate_module,
            "_printed_residue_composition_series_values",
            preserve_old_unmapped_shape,
        )
        migrator._migrate_extract(EXTRACT)
        migrator.finalize()

    with pytest.raises(AssertionError):
        _assert_zhang_residue_components(migrator.result, source_doc)


def test_zhang_v2_twin_pins_positive_run_mass_and_area() -> None:
    root = EXTRACT.parents[3]
    v2 = yaml.safe_load(
        (root / "data/literature/extracts-v2/zhang-2021-acsesc-si.yaml").read_text()
    )
    rows = {row["observation_id"].rsplit("::", 1)[-1]: row for row in v2["observations"]}
    assert all(
        rows[f"zhang_si_table_s1_{sample.lower()}_mass_loss"]["experiment_id"].endswith(
            "::experiment::zhang_si_vacuum_free_evaporation"
        )
        for sample in ZHANG_TIME_MIN_AND_SECONDS
    )
    for sample, (mass_mg, area_mm2) in ZHANG_INITIAL_MASS_MG_AND_AREA_MM2.items():
        row = rows[f"zhang_si_table_s1_{sample.lower()}_mass_loss"]
        for key, value, printed_header in (
            ("sample_mass_mg", mass_mg, "Weight Before Exp. (mg)"),
            ("exposed_area_mm2", area_mm2, "Surface Before Exp. (mm²)"),
        ):
            condition = row["point_conditions"][key]
            assert Decimal(str(condition["state"]["value"])) == Decimal(
                str(value)
            )
            assert condition["locator"]["page"] == 9
            assert condition["locator"]["table"] == "S1"
            assert condition["locator"]["note"] == (
                f"row={sample}; {printed_header}"
            )
