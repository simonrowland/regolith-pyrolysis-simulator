from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from simulator.campaigns import (
    CampaignHoldAcquisitionRefusal,
    CampaignManager,
)
from simulator.extraction import ExtractionMixin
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
    max_hours: float | None = None,
) -> dict:
    manager = _manager(dt_s)
    if max_hours is not None:
        manager.overrides["C2A_STAGED"] = {"max_hours": max_hours}
    dt_h = dt_s / 3600.0
    stages = manager._c2a_staged_enabled_stages()
    melt = MeltState(campaign=CampaignPhase.C2A_STAGED)
    record = BatchRecord()
    transitions = []
    previous_stage = None

    for step in range(round(12.0 / dt_h)):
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
                "elapsed_h": manager._process_time_at_step(step + 1),
                "transitions": transitions,
                "termination": dict(manager.last_c2a_staged_termination or {}),
                "max_hold_h": manager._configured_staged_max_hold_hr(
                    CampaignPhase.C2A_STAGED
                ),
                "stop": dict(manager.last_campaign_stop or {}),
            }
    raise AssertionError("fixed-duration C2A staged campaign did not end")


def _run_staged_depletion(dt_s: float, *, max_hours: float | None = None) -> dict:
    manager = _manager(dt_s)
    manager.overrides["C2A_STAGED"] = {"depletion_flux_decay_fraction": 0.1}
    if max_hours is not None:
        manager.overrides["C2A_STAGED"]["max_hours"] = max_hours
    dt_h = dt_s / 3600.0
    melt = MeltState(campaign=CampaignPhase.C2A_STAGED)

    for step in range(20):
        melt.campaign_hour = step * dt_h
        flux = EvaporationFlux(
            total_kg_hr=2.0 if step == 0 else 0.0,
            species_kg_hr={
                "Na": 2.0 if step == 0 else 0.0,
                "K": 2.0 if step == 0 else 0.0,
            },
        )
        if manager.check_endpoint(
            melt,
            flux,
            CondensationTrain(),
            BatchRecord(),
        ):
            return {
                "steps": step + 1,
                "elapsed_h": manager._process_time_at_step(step + 1),
                "termination": dict(manager.last_c2a_staged_termination or {}),
                "stop": dict(manager.last_campaign_stop or {}),
            }
    raise AssertionError("depletion-driven C2A staged campaign did not end")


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

    for step in range(round(3.0 / dt_h)):
        melt.campaign_hour = step * dt_h
        if manager.check_endpoint(
            melt,
            _flux(),
            CondensationTrain(),
            BatchRecord(),
        ):
            return {
                "steps": step + 1,
                "elapsed_h": manager._process_time_at_step(step + 1),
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


def _run_c4_post_acquisition_wall(dt_s: float) -> dict:
    setpoints = _setpoints()
    setpoints["campaigns"]["C4"]["max_process_wall_clock_hr"] = 1.5
    manager = _manager(dt_s, setpoints)
    dt_h = dt_s / 3600.0
    melt = MeltState(campaign=CampaignPhase.C4, temperature_C=1600.0)
    record = BatchRecord()

    for step in range(round(3.0 / dt_h)):
        melt.campaign_hour = step * dt_h
        if step:
            melt.temperature_C = 1500.0
        if manager.check_endpoint(
            melt,
            _flux(),
            CondensationTrain(),
            record,
            atom_ledger=_c4_ledger(),
        ):
            return {
                "steps": step + 1,
                "elapsed_h": manager._process_time_at_step(step + 1),
                "termination": dict(manager.last_c4_termination or {}),
            }
        record.snapshots.append(
            HourSnapshot(
                campaign=CampaignPhase.C4,
                duration_h=dt_h,
                temperature_C=float(melt.temperature_C),
                evap_flux=_flux(),
            )
        )
    raise AssertionError("post-acquisition process wall did not end C4")


def _c4_transport_hold() -> dict:
    return {
        "nominal_ramp_rate_C_hr": 10.0,
        "actual_ramp_rate_C_hr": 0.0,
        "throttle_reason": "test_transport_hold",
    }


def _run_c4_held_preheat_cap(dt_s: float) -> dict:
    setpoints = _setpoints()
    setpoints["campaigns"]["C4"]["max_target_acquisition_hr"] = 0.5
    setpoints["campaigns"]["C4"]["max_process_wall_clock_hr"] = 0.5
    manager = _manager(dt_s, setpoints)
    dt_h = dt_s / 3600.0
    melt = MeltState(campaign=CampaignPhase.C4, temperature_C=1220.0)
    record = BatchRecord()
    transport_state = _c4_transport_hold()

    for step in range(round(2.0 / dt_h)):
        melt.campaign_hour = step * dt_h
        if manager.check_endpoint(
            melt,
            _flux(),
            CondensationTrain(),
            record,
            transport_state=transport_state,
            atom_ledger=_c4_ledger(),
        ):
            return {
                "steps": step + 1,
                "elapsed_h": manager._process_time_at_step(step + 1),
                "termination": dict(manager.last_c4_termination or {}),
            }
        record.snapshots.append(
            HourSnapshot(
                campaign=CampaignPhase.C4,
                duration_h=dt_h,
                temperature_C=float(melt.temperature_C),
                evap_flux=_flux(),
                nominal_ramp_rate_C_hr=10.0,
                actual_ramp_rate_C_hr=0.0,
                throttle_reason="test_transport_hold",
            )
        )
    raise AssertionError("held-preheat wall cap did not end C4")


def _run_c6_hold(
    dt_s: float,
    *,
    min_hold_h: float | None = None,
    composition_endpoint_met: bool = False,
) -> dict:
    manager = _manager(dt_s)
    if min_hold_h is not None:
        manager.overrides["C6"] = {"min_hold_hr": min_hold_h}
    dt_h = dt_s / 3600.0
    melt = MeltState(
        campaign=CampaignPhase.C6,
        temperature_C=1400.0,
        composition_kg=(
            {"MgO": 1.0}
            if composition_endpoint_met
            else {"SiO2": 50.0, "Al2O3": 50.0}
        ),
    )
    record = BatchRecord()

    for step in range(round(22.0 / dt_h)):
        melt.campaign_hour = step * dt_h
        if manager.check_endpoint(
            melt,
            _flux(),
            CondensationTrain(),
            record,
        ):
            held_steps = 1 + sum(
                snapshot.campaign == CampaignPhase.C6
                and snapshot.c6_at_hold_target
                for snapshot in record.snapshots
            )
            return {
                "steps": step + 1,
                "elapsed_h": manager._process_time_at_step(step + 1),
                "held_steps": held_steps,
                "held_h": manager._process_time_at_step(held_steps),
                "stop": dict(manager.last_campaign_stop or {}),
            }
        record.snapshots.append(
            HourSnapshot(
                campaign=CampaignPhase.C6,
                duration_h=dt_h,
                temperature_C=1400.0,
                c6_at_hold_target=True,
            )
        )
    raise AssertionError("C6 hold endpoint did not end")


def _run_c3_staged_endpoint(campaign: CampaignPhase, dt_s: float) -> dict:
    manager = _manager(dt_s)
    manager.overrides["C3"] = {"staged_duration_h": 2.5}
    dt_h = dt_s / 3600.0
    melt = MeltState(campaign=campaign)
    record = BatchRecord(path="A_staged")

    for step in range(round(4.0 / dt_h)):
        melt.campaign_hour = step * dt_h
        if manager.check_endpoint(
            melt,
            _flux(),
            CondensationTrain(),
            record,
        ):
            return {
                "steps": step + 1,
                "elapsed_h": manager._process_time_at_step(step + 1),
                "stop": dict(manager.last_campaign_stop or {}),
            }
    raise AssertionError(f"{campaign.name} staged endpoint did not end")


def _run_c7_max_hours(dt_s: float) -> dict:
    manager = _manager(dt_s)
    manager.overrides["C7"] = {"max_hours": 2.0}
    dt_h = dt_s / 3600.0
    melt = MeltState(campaign=CampaignPhase.C7_CA_ALUMINOTHERMIC)

    for step in range(round(3.0 / dt_h)):
        melt.campaign_hour = step * dt_h
        if manager.check_endpoint(
            melt,
            _flux(),
            CondensationTrain(),
            BatchRecord(),
        ):
            return {
                "steps": step + 1,
                "elapsed_h": manager._process_time_at_step(step + 1),
                "stop": dict(manager.last_campaign_stop or {}),
            }
    raise AssertionError("C7 max_hours override did not end")


def _run_c7_max_hours_limit(dt_s: float, max_hours: float) -> dict:
    manager = _manager(dt_s)
    manager.overrides["C7"] = {"max_hours": max_hours}
    dt_h = dt_s / 3600.0
    melt = MeltState(campaign=CampaignPhase.C7_CA_ALUMINOTHERMIC)

    for step in range(round((max_hours + 2.0) / dt_h)):
        melt.campaign_hour = step * dt_h
        if manager.check_endpoint(
            melt,
            _flux(),
            CondensationTrain(),
            BatchRecord(),
        ):
            return {
                "steps": step + 1,
                "elapsed_h": manager._process_time_at_step(step + 1),
                "stop": dict(manager.last_campaign_stop or {}),
            }
    raise AssertionError("C7 max_hours override did not end")


def _assert_c6_acquisition_refuses_at_step(
    manager,
    melt,
    step: int,
    *,
    expected_campaign_hour: float = 2.0,
) -> None:
    melt.campaign_hour = step * manager._process_dt_h
    with pytest.raises(CampaignHoldAcquisitionRefusal) as refusal:
        manager.check_endpoint(
            melt,
            _flux(),
            CondensationTrain(),
            BatchRecord(),
        )
    assert refusal.value.diagnostic["completed_campaign_hour"] == pytest.approx(
        expected_campaign_hour
    )


def _shuttle_probe_step(
    campaign_hour: float,
    *,
    previous_phase: str = "",
) -> SimpleNamespace:
    def noop(*_args, **_kwargs):
        return None

    probe = SimpleNamespace(
        _shuttle_injected_this_hr=0.0,
        _shuttle_reduced_this_hr=0.0,
        _shuttle_metal_this_hr=0.0,
        melt=SimpleNamespace(
            campaign=CampaignPhase.C3_K,
            campaign_hour=campaign_hour,
        ),
        record=SimpleNamespace(path="B", snapshots=[]),
        _transfer_condensed_species=noop,
        _top_up_c3_alkali_credit=noop,
        _freeze_gate_enabled=lambda: False,
        _shuttle_inject_K=noop,
        _shuttle_inject_Na=noop,
        _shuttle_phase=previous_phase,
        _pending_shuttle_bakeout_cycle_increment="",
    )
    ExtractionMixin._step_shuttle(probe)
    return probe


@pytest.mark.parametrize("dt_s", SUBHOUR_STEPS_S)
def test_c2a_staged_max_hold_clamp_completes_in_process_hours(dt_s: float):
    short = _run_staged_fixed_duration(dt_s)
    hourly = _run_staged_fixed_duration(3600.0)

    assert short["elapsed_h"] == hourly["elapsed_h"] == 9.0
    assert "flags" not in short["termination"]
    assert "flags" not in hourly["termination"]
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


def test_c2a_staged_endpoint_builds_one_stage_plan_per_evaluation():
    manager = _manager(2160.0)
    build_stage_plan = manager._c2a_staged_stage_plan
    calls = 0

    def counted_stage_plan(stages=None):
        nonlocal calls
        calls += 1
        return build_stage_plan(stages)

    manager._c2a_staged_stage_plan = counted_stage_plan

    assert manager.check_endpoint(
        MeltState(campaign=CampaignPhase.C2A_STAGED),
        _flux(),
        CondensationTrain(),
        BatchRecord(),
    ) is False
    assert calls == 1


@pytest.mark.parametrize(
    ("dt_s", "expected_steps"),
    [(3600.0, [2, 1]), (1800.0, [4, 2])],
)
def test_c2a_stage_duration_owner_keeps_legacy_whole_hour_policy(
    dt_s: float,
    expected_steps: list[int],
):
    manager = _manager(dt_s)
    stage_plan = manager._c2a_staged_stage_plan([
        {"duration_h": 2.5},
        {"duration_h": 0.5},
    ])

    assert [duration_h for _stage, duration_h, _steps, _rounded in stage_plan] == [
        2,
        1,
    ]
    assert [steps for _stage, _duration_h, steps, _rounded in stage_plan] == (
        expected_steps
    )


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


def test_c2a_staged_campaign_ceiling_uses_sum_of_stage_step_limits():
    short = _run_staged_fixed_duration(2160.0, track_stages=True)
    hourly = _run_staged_fixed_duration(3600.0, track_stages=True)

    assert short["transitions"] == [
        (0, "alkali_early_fe"),
        (7, "sio_window"),
        (12, "fe_hot_hold"),
        (14, "cool_for_na_shuttle"),
    ]
    assert short["steps"] == 16
    assert short["elapsed_h"] == pytest.approx(9.6)
    assert short["termination"]["reason"] == "fixed_duration"
    assert short["termination"]["flags"] == [{
        "type": "campaign_duration_rounded_up_to_step_grid",
        "configured_h": 9.0,
        "actual_h": pytest.approx(9.6),
    }]
    assert hourly["steps"] == 9
    assert hourly["elapsed_h"] == 9.0
    assert hourly["termination"]["campaign_hour"] == 8
    assert "flags" not in hourly["termination"]


def test_c2a_staged_operator_cap_truncates_last_stage_with_typed_flag():
    result = _run_staged_fixed_duration(2160.0, max_hours=8.5)

    assert result["steps"] == 15
    assert result["elapsed_h"] == pytest.approx(9.0)
    assert result["stop"] == {
        "stop_reason": "time_cap",
        "detail": "max_hours",
    }
    assert result["termination"]["flags"] == [{
        "type": "staged_duration_truncated_by_campaign_cap",
        "stage_name": "cool_for_na_shuttle",
        "hours_lost": pytest.approx(0.6),
    }]


@pytest.mark.parametrize(
    (
        "dt_s",
        "max_hours",
        "expected_steps",
        "expected_elapsed_h",
        "stage",
        "hours_lost",
    ),
    [
        (3600.0, 8.0, 8, 8.0, "cool_for_na_shuttle", 1.0),
        (3600.0, 4.0, 4, 4.0, "sio_window", 5.0),
        (3600.0, 7.0, 7, 7.0, "fe_hot_hold", 2.0),
        (2160.0, 8.0, 14, 8.4, "cool_for_na_shuttle", 1.2),
    ],
)
def test_c2a_cap_on_stage_boundary_flags_first_stage_losing_time(
    dt_s: float,
    max_hours: float,
    expected_steps: int,
    expected_elapsed_h: float,
    stage: str,
    hours_lost: float,
):
    result = _run_staged_fixed_duration(dt_s, max_hours=max_hours)

    assert result["steps"] == expected_steps
    assert result["elapsed_h"] == pytest.approx(expected_elapsed_h)
    assert result["termination"]["flags"] == [{
        "type": "staged_duration_truncated_by_campaign_cap",
        "stage_name": stage,
        "hours_lost": pytest.approx(hours_lost),
    }]


def test_c2a_staged_depletion_rounding_flag_uses_executed_steps():
    result = _run_staged_depletion(2160.0)

    assert result["steps"] == 11
    assert result["elapsed_h"] == pytest.approx(6.6)
    assert result["termination"]["flags"] == [{
        "type": "campaign_duration_rounded_up_to_step_grid",
        "configured_h": 9.0,
        "actual_h": pytest.approx(6.6),
    }]


def test_c2a_staged_depletion_cap_flag_names_active_stage():
    result = _run_staged_depletion(2160.0, max_hours=3.5)

    assert result["steps"] == 6
    assert result["elapsed_h"] == pytest.approx(3.6)
    assert result["stop"] == {
        "stop_reason": "time_cap",
        "detail": "max_hours",
    }
    assert result["termination"]["flags"] == [{
        "type": "staged_duration_truncated_by_campaign_cap",
        "stage_name": "sio_window",
        "hours_lost": pytest.approx(6.0),
    }]


def test_c2a_staged_hourly_operator_cap_matches_max_hours_stop():
    result = _run_staged_fixed_duration(3600.0, max_hours=9.0)

    assert result["steps"] == 9
    assert result["elapsed_h"] == 9.0
    assert result["termination"]["reason"] == "max_hours"
    assert result["stop"] == {
        "stop_reason": "time_cap",
        "detail": "max_hours",
    }


def test_c2a_staged_operator_cap_equal_to_configured_sum_keeps_derived_grid():
    result = _run_staged_fixed_duration(2160.0, max_hours=9.0)

    assert result["steps"] == 16
    assert result["elapsed_h"] == pytest.approx(9.6)
    assert result["termination"]["reason"] == "fixed_duration"
    assert result["termination"]["flags"] == [{
        "type": "campaign_duration_rounded_up_to_step_grid",
        "configured_h": 9.0,
        "actual_h": pytest.approx(9.6),
    }]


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


def test_c4_hourly_limit_just_above_integer_keeps_third_tick():
    result = _run_c4_window(3600.0, max_hours=2.0000000005)

    assert result["steps"] == 3
    assert result["elapsed_h"] == 3.0
    assert result["termination"]["completed_window_hr"] == 3.0


@pytest.mark.parametrize("dt_s", SUBHOUR_STEPS_S)
def test_c4_post_acquisition_wall_cap_counts_subhour_steps(dt_s: float):
    short = _run_c4_post_acquisition_wall(dt_s)
    hourly = _run_c4_post_acquisition_wall(3600.0)

    assert short["elapsed_h"] == 1.5
    assert short["termination"]["elapsed_hours"] == 1.5
    assert short["termination"]["outcome"] == "c4_process_window_lost"
    assert hourly["steps"] == 2
    assert hourly["elapsed_h"] == 2.0
    assert hourly["termination"]["elapsed_hours"] == 2.0


@pytest.mark.parametrize("dt_s", SUBHOUR_STEPS_S)
def test_c4_held_preheat_wall_cap_counts_subhour_steps(dt_s: float):
    short = _run_c4_held_preheat_cap(dt_s)
    hourly = _run_c4_held_preheat_cap(3600.0)

    assert short["elapsed_h"] == hourly["elapsed_h"] == 1.0
    assert short["termination"]["outcome"] == "c4_preheat_wall_clock_exhausted"
    assert short["termination"]["acquisition_opportunity_hr"] == 0.0
    assert hourly["steps"] == 1


@pytest.mark.parametrize("campaign", [CampaignPhase.C3_K, CampaignPhase.C3_NA])
def test_c3_staged_fractional_duration_is_preserved_below_hourly_dt(
    campaign: CampaignPhase,
):
    half_hour = _run_c3_staged_endpoint(campaign, 1800.0)
    nonbinary = _run_c3_staged_endpoint(campaign, 1200.0)
    hourly = _run_c3_staged_endpoint(campaign, 3600.0)

    assert half_hour["steps"] == 5
    assert half_hour["elapsed_h"] == 2.5
    assert nonbinary["steps"] == 8
    assert nonbinary["elapsed_h"] == pytest.approx(8.0 / 3.0)
    assert hourly["steps"] == 2
    assert hourly["elapsed_h"] == 2.0
    assert half_hour["stop"]["detail"] == "staged_duration"
    assert nonbinary["stop"]["detail"] == "staged_duration"
    assert hourly["stop"]["detail"] == "staged_duration"


@pytest.mark.parametrize("dt_s", SUBHOUR_STEPS_S)
def test_c6_hold_cap_counts_process_time_and_is_hourly_identical(dt_s: float):
    short = _run_c6_hold(dt_s)
    hourly = _run_c6_hold(3600.0)

    assert short["elapsed_h"] == hourly["elapsed_h"] == 20.0
    assert short["held_h"] == hourly["held_h"] == 20.0
    assert short["stop"] == hourly["stop"] == {
        "stop_reason": "time_cap",
        "detail": "max_hold",
    }


def test_c6_minimum_hold_waits_for_process_hours():
    result = _run_c6_hold(
        900.0,
        min_hold_h=2.0,
        composition_endpoint_met=True,
    )

    assert result["steps"] == 8
    assert result["elapsed_h"] == result["held_h"] == 2.0
    assert result["stop"] == {
        "stop_reason": "endpoint_met",
        "detail": "composition_endpoint",
    }


def test_c6_acquisition_cap_uses_integer_step_index_at_1200_seconds():
    setpoints = _setpoints()
    setpoints["campaigns"]["C6"]["max_target_acquisition_hr"] = 2.0
    manager = _manager(1200.0, setpoints)
    melt = MeltState(campaign=CampaignPhase.C6, temperature_C=1300.0)
    dt_h = 1200.0 / 3600.0

    for step in range(5):
        melt.campaign_hour = step * dt_h
        assert manager.check_endpoint(
            melt,
            _flux(),
            CondensationTrain(),
            BatchRecord(),
        ) is False
    _assert_c6_acquisition_refuses_at_step(manager, melt, 5)


def test_c6_acquisition_cap_uses_integer_step_index_at_1040_seconds():
    setpoints = _setpoints()
    setpoints["campaigns"]["C6"]["max_target_acquisition_hr"] = 13.0
    manager = _manager(1040.0, setpoints)
    melt = MeltState(campaign=CampaignPhase.C6, temperature_C=1300.0)
    dt_h = 1040.0 / 3600.0

    for step in range(44):
        melt.campaign_hour = step * dt_h
        assert manager.check_endpoint(
            melt,
            _flux(),
            CondensationTrain(),
            BatchRecord(),
        ) is False
    _assert_c6_acquisition_refuses_at_step(
        manager,
        melt,
        44,
        expected_campaign_hour=13.0,
    )


def test_c7_two_hour_override_ends_at_six_1200_second_steps():
    nonbinary = _run_c7_max_hours(1200.0)
    hourly = _run_c7_max_hours(3600.0)

    assert nonbinary["steps"] == 6
    assert nonbinary["elapsed_h"] == 2.0
    assert hourly["steps"] == 2
    assert hourly["elapsed_h"] == 2.0
    assert nonbinary["stop"] == hourly["stop"] == {
        "stop_reason": "time_cap",
        "detail": "max_hours",
    }


def test_c7_thirteen_hour_limit_ends_at_step_45_for_1040_second_steps():
    result = _run_c7_max_hours_limit(1040.0, 13.0)

    assert result["steps"] == 45
    assert result["elapsed_h"] == pytest.approx(13.0)
    assert result["stop"] == {
        "stop_reason": "time_cap",
        "detail": "max_hours",
    }


@pytest.mark.parametrize(
    ("campaign", "campaign_key", "voltage_V"),
    [
        (CampaignPhase.C5, "C5", 2.5),
        (CampaignPhase.MRE_BASELINE, "mre_baseline", 2.45),
    ],
)
def test_low_current_endpoints_count_integer_steps_at_1200_seconds(
    campaign: CampaignPhase,
    campaign_key: str,
    voltage_V: float,
):
    setpoints = _setpoints()
    endpoint_key = "endpoint" if campaign == CampaignPhase.C5 else "soft_endpoint"
    setpoints["campaigns"][campaign_key][endpoint_key]["consecutive_hours"] = 2
    manager = _manager(1200.0, setpoints)
    manager._mre_current_signal_armed = lambda *_args, **_kwargs: True
    melt = MeltState(
        campaign=campaign,
        mre_voltage_V=voltage_V,
        mre_current_A=0.0,
    )
    if campaign == CampaignPhase.C5:
        melt.mre_c5_on_final_rung = True
    record = BatchRecord(branch="one")
    dt_h = 1200.0 / 3600.0

    for step in range(6):
        melt.campaign_hour = step * dt_h
        ended = manager.check_endpoint(
            melt,
            _flux(),
            CondensationTrain(),
            record,
        )
        assert ended is (step == 5)

    assert melt.mre_low_current_hours == 2.0
    assert manager.last_campaign_stop == {
        "stop_reason": "endpoint_met",
        "detail": "low_current",
    }


@pytest.mark.parametrize(
    ("dt_s", "expected_steps", "expected_times"),
    [
        (2000.0, [6], [10.0 / 3.0]),
        (3600.0, [3, 9], [3.0, 9.0]),
    ],
)
def test_c3_bakeout_cycle_counter_tracks_phase_transitions(
    dt_s: float,
    expected_steps: list[int],
    expected_times: list[float],
):
    dt_h = dt_s / 3600.0
    probe = None
    transition_steps = []
    transition_times = []

    for step in range(11):
        campaign_hour = step * dt_h
        if probe is None:
            probe = _shuttle_probe_step(campaign_hour)
        else:
            probe._pending_shuttle_bakeout_cycle_increment = ""
            probe.melt.campaign_hour = campaign_hour
            ExtractionMixin._step_shuttle(probe)
        if probe._pending_shuttle_bakeout_cycle_increment:
            transition_steps.append(step)
            transition_times.append(campaign_hour)
        probe.record.snapshots.append(SimpleNamespace(
            campaign=CampaignPhase.C3_K,
            shuttle_phase=probe._shuttle_phase,
        ))

    assert transition_steps == expected_steps
    assert transition_times == pytest.approx(expected_times)
    assert probe is not None
    assert probe.melt.campaign_hour == pytest.approx(10 * dt_h)
    assert probe._shuttle_phase == "bakeout"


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
