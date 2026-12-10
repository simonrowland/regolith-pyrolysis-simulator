"""Regression coverage for YK's printed vacuum and oxygen pressures."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import warnings

import pytest
import yaml

import simulator.battery.migrate as battery_migrate
from simulator.battery.enums import Engine, Rail, ValueKind
from simulator.battery.score import ScoreContext, score_store
from tests.battery.factories import migrate_one_extract

ROOT = Path(__file__).resolve().parents[1]
EXTRACT = (
    ROOT
    / "data/literature/extracts/"
    "yakovlev-kosolapov-1972-basalt-fractional-vaporization.yaml"
)


def _document() -> dict:
    return yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))


def _assert_yk_pressure_conversion(experiment: dict) -> None:
    pressure = experiment["pressure_environment"]["total_pressure_Pa"]
    pressure_state = pressure["state"]
    assert pressure_state["tag"] == "value"
    pressure_value = pressure_state["value"]
    assert Decimal(pressure_value["point"]) == battery_migrate.torr_to_pa(
        Decimal("1e-6")
    )
    assert pressure_value["approximate"] is True
    assert "~10^-6 torr" in pressure["locator"]["note"]

    oxygen = experiment["fO2_control"]["oxygen_partial_pressure_Pa"]
    oxygen_state = oxygen["state"]
    assert oxygen_state["tag"] == "value"
    oxygen_value = oxygen_state["value"]
    assert Decimal(oxygen_value["point"]) == battery_migrate.torr_to_pa(
        Decimal("1e-7")
    )
    assert oxygen_value["approximate"] is True
    assert "pO2 10^-7 torr" in oxygen["locator"]["note"]

    for locator in (pressure["locator"], oxygen["locator"]):
        assert locator["page"] == 1
        assert locator["pdf_page_index"] == 0
        assert locator["section"] == "experimental method"


def test_yk_pressure_values_recompute_and_pin_printed_tokens() -> None:
    experiment = _document()["experiments"][0]
    _assert_yk_pressure_conversion(experiment)


def test_yk_recompute_rejects_a_rounded_torr_conversion(monkeypatch) -> None:
    experiment = _document()["experiments"][0]
    monkeypatch.setattr(
        battery_migrate,
        "torr_to_pa",
        lambda pressure: pressure * Decimal("133.322"),
    )

    with pytest.raises(AssertionError):
        _assert_yk_pressure_conversion(experiment)


def test_yk_builtin_probe_clears_pressure_refusal() -> None:
    migrator = migrate_one_extract(ROOT, EXTRACT, index={}, aliases={})
    migrator.finalize()
    result = migrator.result
    assert result.validation is not None
    assert result.validation.hard_issues == ()

    experiment = next(
        item
        for item in result.experiments.values()
        if item.experiment_id.endswith("basalt-fractional-vaporization")
    )
    assert experiment.pressure_environment.total_pressure_Pa.state.is_value
    pressure = experiment.pressure_environment.total_pressure_Pa.state.value
    assert pressure.kind is ValueKind.POINT
    assert pressure.approximate is True
    assert experiment.fO2_control is not None
    oxygen = experiment.fO2_control.oxygen_partial_pressure_Pa
    assert oxygen is not None and oxygen.state.is_value
    assert oxygen.state.value.kind is ValueKind.POINT
    assert oxygen.state.value.approximate is True

    observations = list(result.observations.values())
    assert len(observations) == 17
    scored = []
    for start in range(0, len(observations), 4):
        observation_slice = observations[start : start + 4]
        context = ScoreContext(
            works=result.works,
            experiments={experiment.experiment_id: experiment},
            observations={
                observation.observation_id: observation
                for observation in observation_slice
            },
            root=ROOT,
        )
        residuals, _candidates = score_store(
            context,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            rail=Rail.RESIDUE_COMPOSITION,
        )
        scored.extend(residuals)
    assert scored
    next_reasons = sorted(
        {
            str(row.refusal.detail["reason"])
            for row in scored
            if row.refusal is not None
        }
    )
    assert "total_pressure_not_stated" not in next_reasons
    assert all(row.numeric is not None or row.refusal is not None for row in scored)
    warnings.warn(
        "YK_NEXT_HIT="
        f"{','.join(next_reasons) if next_reasons else 'none'};"
        f"numeric={sum(row.numeric is not None for row in scored)};"
        f"refused={sum(row.refusal is not None for row in scored)}",
        UserWarning,
        stacklevel=1,
    )
