from __future__ import annotations

from pathlib import Path

import yaml
import pytest
from simulator.battery.enums import Engine, NoticeKind
from simulator.battery.migrate import Migrator
from simulator.battery.residue import (
    ResidueInventoryRefusal,
    _duration_seconds_with_source,
    _mass_loss_schedule_preset,
    _mass_loss_thermal_segments,
    predict_mass_loss_fraction,
)
from simulator.battery.score import predict_with_engine

ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/kems-026-markova-1984.yaml"
METHOD_QUOTE = (
    "The temperature step was 70°, duration of the temperature step 15 min."
)


def test_markova_1984_uses_flagged_table_grid_schedule_without_extract_total() -> None:
    document = yaml.safe_load(EXTRACT.read_text())
    method = next(
        item
        for item in document["species"]["SiO2"]["context"]
        if item["observation_id"] == "markova_1984_kems_method_stepwise_heating"
    )
    assert method["values"]["temperature_step_C"] == 70.0
    assert method["values"]["step_duration_min"] == 15.0
    method_locator = method["locator"]
    assert method_locator["published_page"] == 509
    assert method_locator["pdf_page_index"] == 0
    method_pin = next(
        item
        for item in document["fidelity_samples"]
        if item.get("path", "").endswith("values.temperature_step_C")
    )
    assert method_pin["locator"]["paragraph"] == METHOD_QUOTE

    migrator = Migrator(root=ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    rows = [
        observation
        for observation in migrator.result.observations.values()
        if observation.source_id == "kems-026-markova-1984"
        and observation.identity.quantity.is_value
        and observation.identity.quantity.value.value == "mass_loss_fraction"
    ]
    assert len(rows) == 24
    step_tables = {
        item["values"]["composition_id"]: item["values"]["series"]
        for block in document["species"].values()
        for item in block.get("observations", ())
        if item.get("observation_id", "").startswith(
            "markova_1984_table2_residual_melt_"
        )
        if isinstance(item.get("values"), dict)
        and "composition_id" in item["values"]
        and "series" in item["values"]
    }
    scheduled_rows = 0
    heated_rows = 0
    initial_rows = 0
    for row in rows:
        experiment = migrator.result.experiments[row.experiment_id]
        temperature = row.identity.temperature_K
        temperature_K = (
            float(temperature.value)
            if temperature is not None and temperature.is_value
            else None
        )
        sample_id = experiment.experiment_id.rsplit("::", 1)[-1]
        preset = _mass_loss_schedule_preset(
            experiment, row, document, temperature_K
        )
        if temperature_K is None:
            initial_rows += 1
            assert preset is experiment
            duration_s, duration_source = _duration_seconds_with_source(
                experiment, row
            )
            assert duration_s is None
            assert "published_page=510" in duration_source
            assert "15 minutes for each printed temperature step." not in duration_source
            prediction = predict_with_engine(
                Engine.INTERNAL_ANALYTICAL, row, experiment=experiment
            )
            assert prediction.refusal_detail["reason"] == "temperature_not_stated"
            continue

        heated_rows += 1
        assert preset is not experiment
        duration_s, duration_source = _duration_seconds_with_source(preset, row)
        expected_steps = [
            (float(item["T_C"]) + 273.15, 900.0)
            for item in step_tables[sample_id]
            if item.get("T_C") is not None
            and float(item["T_C"]) > 0.0
            and float(item["T_C"]) <= temperature_K - 273.15 + 0.01
        ]
        assert duration_s == len(expected_steps) * 900.0
        assert "scoring_preset.markova_1984_step_schedule" in duration_source
        assert "published_page=509" in duration_source
        schedule_method = preset.thermal_schedule.method.state.value
        assert "mass_loss_schedule_assumption:" in schedule_method
        assert "step set inferred from the table T grid" in schedule_method
        assert _mass_loss_thermal_segments(preset, temperature_K, duration_s) == (
            max(t for t, _hold in expected_steps),
            0.0,
            tuple(expected_steps),
        )
        prediction = predict_with_engine(
            Engine.INTERNAL_ANALYTICAL, row, experiment=experiment
        )
        assert prediction.refusal_detail is not None
        assert prediction.refusal_detail["reason"] == "sample_mass_not_stated"
        assert "scoring_preset.markova_1984_step_schedule" in prediction.refusal_detail[
            "duration_source"
        ]
        assert any(
            notice.kind is NoticeKind.FALLBACK
            and notice.reason.startswith("mass_loss_schedule_assumption:")
            for notice in prediction.notices
        )
        scheduled_rows += 1

    assert heated_rows == 22
    assert initial_rows == 2
    assert scheduled_rows == 22
    assert max(len(steps) for steps in step_tables.values()) == 12  # T=0 plus 11 holds.
    vi_final_id = (
        "kems-026-markova-1984::markova_1984_table2_residual_melt_"
        "VI_lherzolite::mass_loss_fraction::T=2564.15:h=c7b563f6bfa5"
    )
    vi_final_rows = [
        row
        for row in rows
        if row.observation_id == vi_final_id
    ]
    assert len(vi_final_rows) == 1
    vi_final = vi_final_rows[0]
    assert vi_final.experiment_id.endswith("::VI")
    assert vi_final.identity.temperature_K is not None
    assert vi_final.identity.temperature_K.is_value
    assert str(vi_final.identity.temperature_K.value) == "2564.15"
    vi_final_experiment = migrator.result.experiments[vi_final.experiment_id]
    vi_final_preset = _mass_loss_schedule_preset(
        vi_final_experiment,
        vi_final,
        document,
        float(vi_final.identity.temperature_K.value),
    )
    assert vi_final_preset is not vi_final_experiment
    vi_duration_s, vi_duration_source = _duration_seconds_with_source(
        vi_final_preset, vi_final
    )
    assert vi_duration_s == 9900.0
    assert "published_page=509" in vi_duration_source


def test_markova_1984_pins_step_duration_without_inventing_total() -> None:
    document = yaml.safe_load(EXTRACT.read_text())
    method = next(
        item
        for item in document["species"]["SiO2"]["context"]
        if item["observation_id"] == "markova_1984_kems_method_stepwise_heating"
    )
    assert method["values"]["temperature_step_C"] == 70.0
    assert method["values"]["step_duration_min"] == 15.0
    method_locator = method["locator"]
    assert method_locator["published_page"] == 509
    assert method_locator["pdf_page_index"] == 0
    method_pin = next(
        item
        for item in document["fidelity_samples"]
        if item.get("path", "").endswith("values.temperature_step_C")
    )
    assert method_pin["locator"]["paragraph"] == METHOD_QUOTE

    migrator = Migrator(root=ROOT, index={}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    rows = [
        observation
        for observation in migrator.result.observations.values()
        if observation.source_id == "kems-026-markova-1984"
        and observation.identity.quantity.is_value
        and observation.identity.quantity.value.value == "mass_loss_fraction"
    ]
    assert len(rows) == 24
    for row in rows:
        experiment = migrator.result.experiments[row.experiment_id]
        total_duration = experiment.thermal_schedule.total_duration_s
        assert total_duration is not None and total_duration.state.is_unknown
        duration_s, duration_source = _duration_seconds_with_source(
            experiment, row
        )
        assert duration_s is None
        assert duration_source.startswith("point_conditions.duration_h")
        with pytest.raises(ResidueInventoryRefusal) as refusal:
            predict_mass_loss_fraction(
                "internal-analytical",
                experiment,
                temperature_K=(
                    None
                    if row.identity.temperature_K is None
                    or not row.identity.temperature_K.is_value
                    else float(row.identity.temperature_K.value)
                ),
                observation=row,
            )
        if "point:0" in row.observation_id:
            assert "published_page=510" in duration_source
            assert "15 minutes for each printed temperature step." not in duration_source
            assert refusal.value.reason == "temperature_not_stated"
            assert refusal.value.detail == "identity.temperature_K"
        else:
            assert refusal.value.reason == "duration_not_stated"
            assert "published_page=509" in duration_source
            assert "15 minutes for each printed temperature step." in duration_source
            assert "15 minutes for each printed temperature step." in refusal.value.detail


def test_markova_1984_schedule_assertions_reject_noop_preset(monkeypatch) -> None:
    import simulator.battery.residue as residue_module

    def no_schedule(experiment, *_args, **_kwargs):
        return experiment

    monkeypatch.setattr(residue_module, "_mass_loss_schedule_preset", no_schedule)
    monkeypatch.setitem(globals(), "_mass_loss_schedule_preset", no_schedule)

    with pytest.raises(AssertionError, match="is not"):
        test_markova_1984_uses_flagged_table_grid_schedule_without_extract_total()
