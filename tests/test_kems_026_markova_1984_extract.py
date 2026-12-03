from __future__ import annotations

from pathlib import Path

import yaml
import pytest

from simulator.battery.migrate import Migrator
from simulator.battery.residue import (
    ResidueInventoryRefusal,
    _duration_seconds_with_source,
    predict_mass_loss_fraction,
)

ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/kems-026-markova-1984.yaml"
METHOD_QUOTE = (
    "The temperature step was 70°, duration of the temperature step 15 min."
)


def test_markova_1984_pins_step_duration_without_inventing_total() -> None:
    document = yaml.safe_load(EXTRACT.read_text())
    method = next(
        item
        for item in document["species"]["SiO2"]["context"]
        if item["observation_id"] == "markova_1984_kems_method_stepwise_heating"
    )
    assert method["values"]["temperature_step_C"] == 70.0
    assert method["values"]["step_duration_min"] == 15.0
    assert method["values"]["duration_quote_as_printed"] == METHOD_QUOTE
    method_locator = method["locator"]
    assert method_locator["published_page"] == 509
    assert method_locator["pdf_page_index"] == 0
    method_pin = next(
        item
        for item in document["fidelity_samples"]
        if item.get("path", "").endswith("values.temperature_step_C")
    )
    assert METHOD_QUOTE in method_pin["locator"]["paragraph"]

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
                temperature_K=None,
                observation=row,
            )
        assert refusal.value.reason == "duration_not_stated"
        if "point:0" in row.observation_id:
            assert "published_page=510" in duration_source
            assert "15 minutes for each printed temperature step." not in duration_source
            assert refusal.value.detail == "thermal_schedule.total_duration_s"
        else:
            assert "published_page=509" in duration_source
            assert "15 minutes for each printed temperature step." in duration_source
            assert "15 minutes for each printed temperature step." in refusal.value.detail
