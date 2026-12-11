"""Regression coverage for YK's printed vacuum and oxygen pressures."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import warnings

import pytest
import yaml

import simulator.battery.migrate as battery_migrate
from simulator.battery.enums import Engine, Quantity, Rail, ValueKind
from simulator.battery.records import ThermalSchedule
from simulator.battery.score import ScoreContext, score_store
from tests.battery.factories import migrate_one_extract
from tests.helpers.corpus_paths import regolith_corpus_root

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
    assert oxygen_value["approximate"] is False
    assert "pO2 10^-7 torr" in oxygen["locator"]["note"]

    for locator in (pressure["locator"], oxygen["locator"]):
        assert locator["page"] == 1
        assert locator["pdf_page_index"] == 0
        assert locator["section"] == "experimental method"


def _migrate_yk():
    migrator = migrate_one_extract(ROOT, EXTRACT, index={}, aliases={})
    migrator.finalize()
    result = migrator.result
    assert result.validation is not None
    assert result.validation.hard_issues == ()
    return result


def _assert_yk_identity_oxygen(result) -> None:
    experiment = next(
        item
        for item in result.experiments.values()
        if item.experiment_id.endswith("basalt-fractional-vaporization")
    )
    assert experiment.fO2_control is not None
    expected = experiment.fO2_control.oxygen_partial_pressure_Pa
    assert expected is not None and expected.state.is_value
    assert expected.state.value.kind is ValueKind.POINT
    rows = [
        row
        for row in result.observations.values()
        if row.experiment_id == experiment.experiment_id
        and row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    ]
    assert len(rows) == 17
    for row in rows:
        identity_oxygen = row.identity.fO2_Pa
        assert identity_oxygen is not None and identity_oxygen.is_value
        assert identity_oxygen.value == expected.state.value.point
        condition = (row.point_conditions or {}).get("fO2_Pa")
        assert condition is not None and condition.state.is_value
        assert condition.state.value.kind is ValueKind.POINT
        assert condition.state.value.point == expected.state.value.point
    schedule = experiment.thermal_schedule
    assert isinstance(schedule, ThermalSchedule)
    duration = schedule.total_duration_s
    assert duration is not None and duration.state.is_value
    assert duration.state.value.kind is ValueKind.INTERVAL
    assert duration.state.value.interval_low == Decimal(180)
    assert duration.state.value.interval_high == Decimal(6000)


def test_yk_pressure_values_recompute_and_pin_printed_tokens() -> None:
    experiment = _document()["experiments"][0]
    _assert_yk_pressure_conversion(experiment)

    source_path = (
        "text/yakovlev-kosolapov-1972-basalt-fractional-vaporization/"
        "pdftotext-layout.txt"
    )
    source_bytes = (regolith_corpus_root() / source_path).read_bytes()
    source_sha256 = (
        "43f7999dc4b277b17b9fcf2bd704f9d36be61425217c33704ae90172112312b0"
    )
    assert sha256(source_bytes).hexdigest() == source_sha256
    source_lines = source_bytes.decode("utf-8").splitlines()
    pressure_locator = experiment["pressure_environment"]["total_pressure_Pa"][
        "locator"
    ]
    oxygen_locator = experiment["fO2_control"]["oxygen_partial_pressure_Pa"][
        "locator"
    ]
    for locator, line_range in (
        (pressure_locator, "21-24"),
        (oxygen_locator, "37-38"),
    ):
        assert locator["source_path"] == source_path
        assert locator["source_sha256"] == source_sha256
        assert locator["line_range"] == line_range
    assert "(~ 10_6 тор)" in "\n".join(source_lines[20:24])
    assert "Парциальное\nдавление кислорода" in "\n".join(source_lines[36:38])
    assert "10-7 тор." in source_lines[37]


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
    result = _migrate_yk()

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
    assert oxygen.state.value.approximate is False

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


def test_yk_experiment_oxygen_pressure_maps_to_every_residue_identity() -> None:
    _assert_yk_identity_oxygen(_migrate_yk())


def test_yk_oxygen_mapping_mutation_is_killed(monkeypatch) -> None:
    original = battery_migrate._walk_printed_oxygen

    def ignore_experiment_control(
        obj, fallback, logs, pressures, rejected_logs, *, skip_tables, depth=0
    ):
        if isinstance(obj, dict) and "fO2_control" in obj:
            obj = {key: value for key, value in obj.items() if key != "fO2_control"}
        return original(
            obj,
            fallback,
            logs,
            pressures,
            rejected_logs,
            skip_tables=skip_tables,
            depth=depth,
        )

    monkeypatch.setattr(
        battery_migrate, "_walk_printed_oxygen", ignore_experiment_control
    )
    with pytest.raises(AssertionError):
        _assert_yk_identity_oxygen(_migrate_yk())


def test_experiment_oxygen_pressure_sweep_has_no_unmapped_row_identities() -> None:
    from simulator.battery.migrate import Migrator
    from simulator.battery.score import oxygen_is_scorer_input

    point_experiments: list[tuple[Path, str]] = []
    for path in sorted((ROOT / "data/literature/extracts").glob("*.yaml")):
        raw_text = path.read_text(encoding="utf-8")
        if "oxygen_partial_pressure_Pa:" not in raw_text:
            continue
        document = yaml.safe_load(raw_text)
        if not isinstance(document, Mapping):
            continue
        experiments = document.get("experiments") or ()
        if isinstance(experiments, Mapping):
            experiments = [
                dict(value, experiment_id=key)
                for key, value in experiments.items()
                if isinstance(value, Mapping)
            ]
        for raw_experiment in experiments:
            if not isinstance(raw_experiment, Mapping):
                continue
            control = raw_experiment.get("fO2_control")
            pressure = (
                control.get("oxygen_partial_pressure_Pa")
                if isinstance(control, Mapping)
                else None
            )
            state = (
                pressure.get("state")
                if isinstance(pressure, Mapping)
                else None
            )
            value = state.get("value") if isinstance(state, Mapping) else None
            if isinstance(value, Mapping):
                if value.get("kind") != "point":
                    continue
                value = value.get("point")
            if (
                not isinstance(state, Mapping)
                or state.get("tag") != "value"
                or value in (None, "")
            ):
                continue
            experiment_id = raw_experiment.get("experiment_id") or raw_experiment.get(
                "id"
            )
            if isinstance(experiment_id, str):
                point_experiments.append((path, experiment_id))

    unmapped: list[str] = []
    for path, raw_experiment_id in point_experiments:
        migrator = Migrator(ROOT)
        migrator._migrate_extract(path)
        migrator.finalize()
        experiments = [
            item
            for item in migrator.result.experiments.values()
            if item.experiment_id == raw_experiment_id
            or item.experiment_id.endswith(f"::{raw_experiment_id}")
        ]
        if len(experiments) != 1:
            continue
        experiment = experiments[0]
        rows = [
            row
            for row in migrator.result.observations.values()
            if row.experiment_id == experiment.experiment_id
        ]
        missing = [
            row.observation_id
            for row in rows
            if oxygen_is_scorer_input(
                row.identity,
                (
                    row.identity.composition.value
                    if row.identity.composition is not None
                    and row.identity.composition.is_value
                    else None
                ),
            )[0]
            and (
                row.identity.fO2_Pa is None or row.identity.fO2_Pa.is_unknown
            )
        ]
        if missing:
            unmapped.append(
                f"{path.stem}::{raw_experiment_id} rows={','.join(missing)}"
            )

    warnings.warn(
        "EXPERIMENT_P_O2_SWEEP="
        f"point_controls={len(point_experiments)};"
        f"unmapped={unmapped or 'none'}",
        UserWarning,
        stacklevel=1,
    )
    assert not unmapped
