from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from simulator.campaigns import CampaignManager
from simulator.state import (
    BatchRecord,
    CampaignPhase,
    CondensationTrain,
    EvaporationFlux,
    HourSnapshot,
    MeltState,
)


DATA_DIR = Path(__file__).resolve().parents[1] / "data"
SUBHOUR_STEPS_S = (900.0, 1800.0)


def _setpoints() -> dict:
    return yaml.safe_load((DATA_DIR / "setpoints.yaml").read_text()) or {}


def _manager(dt_s: float, setpoints: dict | None = None) -> CampaignManager:
    manager = CampaignManager(setpoints or _setpoints())
    manager._process_dt_h = float(dt_s) / 3600.0
    return manager


def _flux(mg_kg_hr: float = 0.0) -> EvaporationFlux:
    return EvaporationFlux(
        total_kg_hr=float(mg_kg_hr),
        species_kg_hr={"Mg": float(mg_kg_hr)},
    )


def _c4_ledger() -> SimpleNamespace:
    return SimpleNamespace(
        external_loads=(
            SimpleNamespace(
                account="process.raw_feedstock",
                origin_atom_moles={"feedstock": {"Na": 800.0}},
            ),
            SimpleNamespace(
                account="reservoir.reagent.Na",
                origin_atom_moles={"reagent": {"Na": 200.0}},
            ),
        ),
        atom_moles_by_account=lambda account: (
            {"Na": 1.0, "Mg": 500.0}
            if account == "process.cleaned_melt"
            else {}
        ),
    )


def _run_staged_fixed_duration(
    dt_s: float,
    *,
    track_stages: bool = False,
) -> dict:
    manager = _manager(dt_s)
    dt_h = dt_s / 3600.0
    stages = manager._c2a_staged_enabled_stages()
    melt = MeltState(campaign=CampaignPhase.C2A_STAGED)
    record = BatchRecord()
    transitions = []
    previous_stage = None

    for step in range(round(9.0 / dt_h)):
        melt.campaign_hour = step * dt_h
        if track_stages:
            stage = manager._c2a_staged_stage_by_hour(
                melt.campaign_hour,
                stages,
            )
            assert stage is not None
            if stage["name"] != previous_stage:
                transitions.append((step, stage["name"]))
                previous_stage = stage["name"]
        if manager.check_endpoint(
            melt,
            _flux(),
            CondensationTrain(),
            record,
        ):
            return {
                "steps": step + 1,
                "elapsed_h": (step + 1) * dt_h,
                "transitions": transitions,
                "termination": dict(manager.last_c2a_staged_termination or {}),
                "max_hold_h": manager._configured_staged_max_hold_hr(
                    CampaignPhase.C2A_STAGED
                ),
                "stop": dict(manager.last_campaign_stop or {}),
            }
    raise AssertionError("fixed-duration C2A staged campaign did not end")


def _run_staged_stage_duration(dt_s: float) -> dict:
    setpoints = _setpoints()
    stages = deepcopy(setpoints["campaigns"]["C2A_staged"]["stages"][:2])
    for stage in stages:
        stage["duration_h"] = 1
        stage["depletion_log_slope_epsilon_per_hr"] = 0.01
    setpoints["campaigns"]["C2A_staged"]["stages"] = stages
    manager = _manager(dt_s, setpoints)
    dt_h = dt_s / 3600.0
    melt = MeltState(campaign=CampaignPhase.C2A_STAGED)

    for step in range(round(2.0 / dt_h)):
        melt.campaign_hour = step * dt_h
        if manager.check_endpoint(
            melt,
            _flux(),
            CondensationTrain(),
            BatchRecord(),
        ):
            return {
                "steps": step + 1,
                "elapsed_h": (step + 1) * dt_h,
                "termination": dict(manager.last_c2a_staged_termination or {}),
                "stop": dict(manager.last_campaign_stop or {}),
            }
    raise AssertionError("duration-limited C2A staged campaign did not end")


def _run_c4_acquisition(dt_s: float) -> dict:
    setpoints = _setpoints()
    setpoints["campaigns"]["C4"]["max_target_acquisition_hr"] = 2.0
    manager = _manager(dt_s, setpoints)
    dt_h = dt_s / 3600.0
    melt = MeltState(campaign=CampaignPhase.C4, temperature_C=1220.0)
    record = BatchRecord()

    for step in range(round(2.0 / dt_h)):
        melt.campaign_hour = step * dt_h
        if manager.check_endpoint(
            melt,
            _flux(),
            CondensationTrain(),
            record,
            atom_ledger=_c4_ledger(),
        ):
            return {
                "steps": step + 1,
                "elapsed_h": (step + 1) * dt_h,
                "termination": dict(manager.last_c4_termination or {}),
            }
        record.snapshots.append(
            HourSnapshot(
                campaign=CampaignPhase.C4,
                duration_h=dt_h,
                temperature_C=1220.0,
                evap_flux=_flux(),
            )
        )
    raise AssertionError("C4 acquisition budget did not end")


def _run_c4_window(dt_s: float, max_hours: float = 2.0) -> dict:
    manager = _manager(dt_s)
    manager.overrides["C4"] = {"max_hours": max_hours}
    dt_h = dt_s / 3600.0
    melt = MeltState(campaign=CampaignPhase.C4, temperature_C=1600.0)
    record = BatchRecord()

    for step in range(int(max_hours / dt_h) + 3):
        melt.campaign_hour = step * dt_h
        if manager.check_endpoint(
            melt,
            _flux(),
            CondensationTrain(),
            record,
            atom_ledger=_c4_ledger(),
        ):
            return {
                "steps": step + 1,
                "elapsed_h": (step + 1) * dt_h,
                "termination": dict(manager.last_c4_termination or {}),
            }
        record.snapshots.append(
            HourSnapshot(
                campaign=CampaignPhase.C4,
                duration_h=dt_h,
                temperature_C=1600.0,
                evap_flux=_flux(),
            )
        )
    raise AssertionError("C4 in-window duration did not end")


@pytest.mark.parametrize("dt_s", SUBHOUR_STEPS_S)
def test_c2a_staged_max_hold_clamp_completes_in_process_hours(dt_s: float):
    short = _run_staged_fixed_duration(dt_s)
    hourly = _run_staged_fixed_duration(3600.0)

    assert short["elapsed_h"] == hourly["elapsed_h"] == 9.0
    assert short["max_hold_h"] == hourly["max_hold_h"] == 9.0
    assert short["termination"]["reason"] == "fixed_duration"
    assert hourly["steps"] == 9


def test_c2a_staged_max_hold_clamp_hourly_path_keeps_nine_ticks():
    result = _run_staged_fixed_duration(3600.0)

    assert result["steps"] == 9
    assert result["elapsed_h"] == 9.0
    assert result["termination"] == {
        "reason": "fixed_duration",
        "campaign_hour": 8,
    }
    assert result["stop"] == {
        "stop_reason": "endpoint_met",
        "detail": "fixed_duration",
    }


@pytest.mark.parametrize("dt_s", SUBHOUR_STEPS_S)
def test_c2a_staged_stage_selection_uses_process_hour_boundaries(dt_s: float):
    short = _run_staged_fixed_duration(dt_s, track_stages=True)
    hourly = _run_staged_fixed_duration(3600.0, track_stages=True)
    expected_hours = (0, 4, 7, 8)
    expected_names = (
        "alkali_early_fe",
        "sio_window",
        "fe_hot_hold",
        "cool_for_na_shuttle",
    )

    assert short["elapsed_h"] == hourly["elapsed_h"] == 9.0
    assert [name for _, name in short["transitions"]] == list(expected_names)
    assert [name for _, name in hourly["transitions"]] == list(expected_names)
    assert [step * dt_s / 3600 for step, _ in short["transitions"]] == list(
        expected_hours
    )
    assert [step for step, _ in hourly["transitions"]] == list(expected_hours)


def test_c2a_staged_stage_selection_hourly_boundaries_are_unchanged():
    result = _run_staged_fixed_duration(3600.0, track_stages=True)

    assert result["transitions"] == [
        (0, "alkali_early_fe"),
        (4, "sio_window"),
        (7, "fe_hot_hold"),
        (8, "cool_for_na_shuttle"),
    ]
    assert result["steps"] == 9
    assert result["elapsed_h"] == 9.0


@pytest.mark.parametrize("dt_s", SUBHOUR_STEPS_S)
def test_c2a_staged_duration_cap_ends_at_process_time_boundary(dt_s: float):
    short = _run_staged_stage_duration(dt_s)
    hourly = _run_staged_stage_duration(3600.0)

    assert short["elapsed_h"] == hourly["elapsed_h"] == 2.0
    assert short["termination"]["reason"] == "duration_cap_timeout"
    assert short["termination"]["stage_elapsed_h"] == pytest.approx(1.0)
    assert hourly["steps"] == 2


def test_c2a_staged_duration_cap_hourly_path_keeps_two_ticks():
    result = _run_staged_stage_duration(3600.0)

    assert result["steps"] == 2
    assert result["elapsed_h"] == 2.0
    assert result["termination"]["reason"] == "duration_cap_timeout"
    assert result["termination"]["stage_elapsed_h"] == 1
    assert result["stop"]["stop_reason"] == "time_cap"


@pytest.mark.parametrize("dt_s", SUBHOUR_STEPS_S)
def test_c4_acquisition_budget_counts_process_hours(dt_s: float):
    short = _run_c4_acquisition(dt_s)
    hourly = _run_c4_acquisition(3600.0)

    assert short["elapsed_h"] == hourly["elapsed_h"] == 2.0
    assert short["termination"]["acquisition_opportunity_hr"] == pytest.approx(
        2.0
    )
    assert hourly["steps"] == 2


def test_c4_acquisition_budget_hourly_path_keeps_two_snapshot_ticks():
    result = _run_c4_acquisition(3600.0)

    assert result["steps"] == 2
    assert result["elapsed_h"] == 2.0
    assert result["termination"]["acquisition_opportunity_hr"] == 2.0
    assert result["termination"]["completed_campaign_hour"] == 2.0


@pytest.mark.parametrize("dt_s", SUBHOUR_STEPS_S)
def test_c4_snapshot_window_counts_process_hours(dt_s: float):
    short = _run_c4_window(dt_s)
    hourly = _run_c4_window(3600.0)

    assert short["elapsed_h"] == hourly["elapsed_h"] == 2.0
    assert short["termination"]["completed_window_hr"] == pytest.approx(2.0)
    assert short["termination"]["process_elapsed_hr"] == pytest.approx(2.0)
    assert hourly["steps"] == 2


def test_c4_snapshot_window_hourly_path_keeps_two_snapshot_ticks():
    result = _run_c4_window(3600.0)

    assert result["steps"] == 2
    assert result["elapsed_h"] == 2.0
    assert result["termination"]["completed_window_hr"] == 2.0
    assert result["termination"]["process_elapsed_hr"] == 2.0
    assert result["termination"]["outcome"] == "max_hold_no_signal"


@pytest.mark.parametrize("dt_s", SUBHOUR_STEPS_S)
def test_c4_fractional_hour_window_boundary_uses_step_grid(dt_s: float):
    short = _run_c4_window(dt_s, max_hours=2.5)
    hourly = _run_c4_window(3600.0, max_hours=2.5)

    assert short["elapsed_h"] == 2.5
    assert short["termination"]["completed_window_hr"] == 2.5
    assert short["termination"]["process_elapsed_hr"] == 2.5
    assert hourly["steps"] == 3
    assert hourly["elapsed_h"] == 3.0
    assert hourly["termination"]["completed_window_hr"] == 3.0
    assert hourly["termination"]["process_elapsed_hr"] == 3.0


def test_c4_one_hour_window_at_nonbinary_timestep_has_no_float_drift():
    short = _run_c4_window(1200.0, max_hours=1.0)
    hourly = _run_c4_window(3600.0, max_hours=1.0)

    assert short["steps"] == 3
    assert short["elapsed_h"] == 1.0
    assert short["termination"]["completed_window_hr"] == 1.0
    assert short["termination"]["process_elapsed_hr"] == 1.0
    assert hourly["steps"] == 1
    assert hourly["elapsed_h"] == 1.0
    assert hourly["termination"]["completed_window_hr"] == 1.0
    assert hourly["termination"]["process_elapsed_hr"] == 1.0
