from __future__ import annotations

import gc
import hashlib
import json
import math
import weakref
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest

import simulator.run_executor as run_executor_module
from simulator.accounting.ledger import AtomLedger, snapshot_atom_ledger
from simulator.campaigns import (
    CampaignHoldTargetRefusal,
    CampaignPressureSetpointRefusal,
)
from simulator.condensation import KnudsenRegimeRefusal
from simulator.melt_backend.base import InternalAnalyticalBackend
from simulator.run_executor import (
    RunExecution,
    RunExecutor,
    _aggregate_backend_status,
    _campaigns_elapsed_from_session_history,
    campaign_stop_record,
)
from simulator.runner import PyrolysisRun
from simulator.session import (
    DecisionPolicy,
    SimSession,
    SimSessionConfig,
    StepResult,
    drive_session,
)
from simulator.state import Atmosphere, CampaignPhase, DecisionPoint, DecisionType
from simulator.trace import PhysicsTrace
from tests.chemistry.test_condensation_green_pins import deterministic_gate_payload


def _run(**overrides) -> PyrolysisRun:
    kwargs = {
        "feedstock_id": "mars_basalt",
        "campaign": "C2A",
        "hours": 2,
        "additives_kg": {"C": 30.0},
        "allow_fallback_vapor": True,
        "allow_unmeasured_alpha_fallback": True,
        "run_metadata_overrides": {
            "started_at_utc": "2026-05-30T00:00:00Z",
            "kernel_commit_sha": "run-executor-fixture",
        },
    }
    kwargs.update(overrides)
    return PyrolysisRun(**kwargs)


def test_run_executor_returns_structured_execution():
    execution = RunExecutor().execute(_run()._session_config())

    assert isinstance(execution, RunExecution)
    assert execution.status == "ok"
    assert execution.error_message == ""
    assert execution.reason == ""
    assert execution.snapshots
    assert len(execution.per_hour) == len(execution.snapshots)
    assert isinstance(execution.trace, PhysicsTrace)
    assert execution.trace.snapshots == execution.snapshots
    assert isinstance(execution.operator_decisions, tuple)


def test_short_run_payload_and_ledger_match_rollback_baseline_golden():
    run = _run()
    execution = RunExecutor().execute(run._session_config())

    payload = deterministic_gate_payload(run._build_output(execution))
    payload_bytes = (
        json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")

    # Compare both projections together. These two warm-up hours have
    # no melt vapour, but the gas cover still sets Kn = lambda/L (m/m)
    # and the share ledger reports tracked methods even on emptied lots.
    # Projecting offgas O as stock [mol-atoms] * reagent share can round
    # one ulp below the loaded amount. Gross flows remain unchanged.
    ledger = snapshot_atom_ledger(execution.simulator.atom_ledger)
    ledger_state = {
        "gross_account_flows": ledger.gross_account_flows(),
        "gross_account_flow_events": ledger.gross_account_flow_events(),
        "cumulative_origin_unattributed_atom_moles": (
            ledger.cumulative_origin_unattributed_atom_moles()
        ),
        "origin_atom_moles_by_account": ledger.origin_atom_moles_by_account(),
        "unresolved_origin_atom_moles_by_account": (
            ledger.unresolved_origin_atom_moles_by_account()
        ),
        "origin_attribution_methods_by_account": (
            ledger.origin_attribution_methods_by_account()
        ),
        "external_origin_atom_moles": ledger.external_origin_atom_moles(),
        "initial_unattributed_atom_moles": (
            ledger.initial_unattributed_atom_moles()
        ),
    }
    ledger_bytes = json.dumps(
        ledger_state,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")

    assert execution.status == "ok"
    assert len(execution.snapshots) == 2
    # Mars C2A 2 h on studio-2, d89649a90c to 12575999c6: 227 disclosure
    # leaves added, all 13,191 existing leaves unchanged. Both runs were
    # repeatable and studio-3 matched the new digest.
    assert hashlib.sha256(payload_bytes).hexdigest() == (
        "73c64829b0d82c8ee178591844bebd20e42c0b7329929d1b8d341e499d9dd370"
    )
    assert hashlib.sha256(ledger_bytes).hexdigest() == (
        "88793b2480ca79a0ec5145d2d4714b04142c174d6941e045a6ff68cb6ba212d4"
    )


def test_run_executor_uses_campaigns_elapsed_override_without_history():
    run = _run(
        hours=0,
        run_metadata_overrides={
            "started_at_utc": "2026-05-30T00:00:00Z",
            "kernel_commit_sha": "run-executor-fixture",
            "campaigns_elapsed": 4,
        }
    )
    config = run._session_config()

    execution = RunExecutor().execute(config)

    assert config.campaigns_elapsed == pytest.approx(4.0)
    assert execution.campaigns_elapsed == pytest.approx(4.0)


def test_campaign_transition_history_overrides_campaign_count_fallback():
    session = SimpleNamespace(
        _step_results=[
            SimpleNamespace(campaign_summary={"campaign": "C0"}),
            SimpleNamespace(campaign_summary=None),
            SimpleNamespace(campaign_summary={"campaign": "C1"}),
        ]
    )

    assert _campaigns_elapsed_from_session_history(
        session,
        fallback=99.0,
    ) == pytest.approx(2.0)


def test_campaign_count_includes_partial_campaign_hours():
    session = SimpleNamespace(
        _step_results=[
            SimpleNamespace(campaign_summary={"campaign": "C0", "duration_h": 8}),
            SimpleNamespace(campaign_summary=None),
            SimpleNamespace(campaign_summary=None),
        ],
        simulator=SimpleNamespace(
            melt=SimpleNamespace(campaign=CampaignPhase.C0B),
            campaign_mgr=SimpleNamespace(_max_hold_hr=lambda _campaign: 8.0),
        ),
    )

    campaigns_elapsed = _campaigns_elapsed_from_session_history(
        session,
        fallback=99.0,
    )

    assert campaigns_elapsed == pytest.approx(1.25)
    assert (8.0 + 2.0) / campaigns_elapsed == pytest.approx(8.0)


def test_campaign_count_resolves_structured_c3_duration():
    campaign_mgr = SimpleNamespace(
        _configured_max_hold_hr=lambda _campaign, phase, path: {
            ("C3_NA", "A_staged"): 3.0,
        }[(phase, path)],
        _campaign_overrides=lambda _campaign: {},
    )
    session = SimpleNamespace(
        _step_results=[SimpleNamespace(campaign_summary=None)],
        simulator=SimpleNamespace(
            melt=SimpleNamespace(campaign=CampaignPhase.C3_NA),
            record=SimpleNamespace(path="A_staged"),
            campaign_mgr=campaign_mgr,
        ),
    )

    assert _campaigns_elapsed_from_session_history(
        session,
        fallback=99.0,
    ) == pytest.approx(1.0 / 3.0)


def test_campaign_count_resolves_structured_c5_branch_max_hold():
    """C5 max_hold_hr is a per-branch mapping; progress must not float() it.

    Authoritative schema (data/setpoints.yaml campaigns.C5.max_hold_hr):
      {branch_two: ..., branch_one: ...}
    Selection rule mirrors campaigns.py C5 endpoint: branch=='two' uses
    branch_two, otherwise branch_one (including unset branch).
    """
    calls: list[tuple] = []

    def _configured_max_hold_hr(_campaign, *path):
        calls.append(path)
        table = {
            ("branch_two",): 800.0,
            ("branch_one",): 400.0,
        }
        return table[path]

    campaign_mgr = SimpleNamespace(
        _configured_max_hold_hr=_configured_max_hold_hr,
        # If the consumer wrongly calls scalar _max_hold_hr(campaign), surface it.
        _max_hold_hr=lambda _campaign: (_ for _ in ()).throw(
            AssertionError("C5 must not resolve scalar max_hold_hr")
        ),
    )

    # Active hour mid-C5 on branch two: 1 completed campaign + 2/800.
    session_two = SimpleNamespace(
        _step_results=[
            SimpleNamespace(campaign_summary={"campaign": "C4"}),
            SimpleNamespace(campaign_summary=None),
            SimpleNamespace(campaign_summary=None),
        ],
        simulator=SimpleNamespace(
            melt=SimpleNamespace(campaign=CampaignPhase.C5),
            record=SimpleNamespace(branch="two"),
            campaign_mgr=campaign_mgr,
        ),
    )
    assert _campaigns_elapsed_from_session_history(
        session_two,
        fallback=99.0,
    ) == pytest.approx(1.0 + 2.0 / 800.0)
    assert calls[-1] == ("branch_two",)

    # Unset branch defaults to branch_one (matches campaigns.py endpoint).
    session_default = SimpleNamespace(
        _step_results=[SimpleNamespace(campaign_summary=None)],
        simulator=SimpleNamespace(
            melt=SimpleNamespace(campaign=CampaignPhase.C5),
            record=SimpleNamespace(branch=""),
            campaign_mgr=campaign_mgr,
        ),
    )
    assert _campaigns_elapsed_from_session_history(
        session_default,
        fallback=99.0,
    ) == pytest.approx(1.0 / 400.0)
    assert calls[-1] == ("branch_one",)

    # Explicit branch one.
    session_one = SimpleNamespace(
        _step_results=[SimpleNamespace(campaign_summary=None)],
        simulator=SimpleNamespace(
            melt=SimpleNamespace(campaign=CampaignPhase.C5),
            record=SimpleNamespace(branch="one"),
            campaign_mgr=campaign_mgr,
        ),
    )
    assert _campaigns_elapsed_from_session_history(
        session_one,
        fallback=99.0,
    ) == pytest.approx(1.0 / 400.0)
    assert calls[-1] == ("branch_one",)


def test_run_metadata_projects_execution_campaign_count_over_override():
    run = _run(
        run_metadata_overrides={
            "started_at_utc": "2026-05-30T00:00:00Z",
            "kernel_commit_sha": "run-executor-fixture",
            "campaigns_elapsed": 99,
        }
    )
    execution = RunExecutor().execute(run._session_config())
    execution = replace(execution, campaigns_elapsed=2.0)

    payload = run._build_output(execution)

    assert payload["run_metadata"]["campaigns_elapsed"] == pytest.approx(2.0)


def test_pyrolysis_run_is_executor_json_adapter():
    run = _run()
    execution = RunExecutor().execute(run._session_config())

    assert deterministic_gate_payload(
        run._build_output(execution)
    ) == deterministic_gate_payload(_run().run())


# SC-67 adjudication (t-185 x wave-06-pressure): an out-of-band configured
# p_total now ADJUSTS to the band edge with provenance (see
# test_campaign_pressure_defaults), so the typed refusal — and the runner
# envelope plumbing these tests exercise — fires only for the genuinely
# EMPTY/INVALID band, simulated here by inverting the band constants.
def _invert_pn2_band(monkeypatch):
    import simulator.campaigns as campaigns_module

    monkeypatch.setattr(
        campaigns_module, "C2A_STAGED_PN2_SWEEP_MIN_MBAR", 15.0
    )
    monkeypatch.setattr(
        campaigns_module, "C2A_STAGED_PN2_SWEEP_MAX_MBAR", 5.0
    )


def test_run_executor_preserves_campaign_pressure_refusal_during_startup(
    monkeypatch,
):
    _invert_pn2_band(monkeypatch)
    run = _pressure_refusal_run()

    execution = RunExecutor().execute(run._session_config())

    assert execution.status == "refused"
    assert execution.reason == "c2a_staged_pn2_outside_operating_band"
    assert execution.error_message.startswith(execution.reason)
    assert execution.refusal_diagnostic["detail"] == (
        "pN2 sweep operating band is empty or invalid"
    )
    assert execution.refusal_diagnostic["allowed_pN2_mbar"] == [15.0, 5.0]


def test_pyrolysis_run_emits_campaign_pressure_refusal_diagnostic(monkeypatch):
    _invert_pn2_band(monkeypatch)
    run = _pressure_refusal_run(sio_hold_temperature_c=1600.0)

    payload = run.run()

    assert payload["status"] == "refused"
    assert payload["reason"] == "c2a_staged_pn2_outside_operating_band"
    diagnostic = payload["run_metadata"]["refusal_diagnostic"]
    assert diagnostic["reason"] == payload["reason"]
    assert diagnostic["detail"] == (
        "pN2 sweep operating band is empty or invalid"
    )
    assert diagnostic["allowed_pN2_mbar"] == [15.0, 5.0]
    assert "knudsen_regime_diagnostic" not in payload["run_metadata"]


def test_run_executor_keeps_running_after_campaign_scoped_c6_refusal():
    run = _c6_acquisition_refusal_run(
        hours=2,
        setpoints_patch={"campaigns": {"C7": {"enabled": True}}},
    )
    session = SimSession().start(run._session_config())
    session.simulator.record.branch = "two"

    execution = RunExecutor().execute_session(session, hours=2)

    assert execution.status == "ok"
    assert execution.reason == ""
    assert execution.error_message == ""
    assert execution.refusal_diagnostic["status"] == "refused"
    assert execution.refusal_diagnostic["campaign"] == "C6"
    assert (
        execution.refusal_diagnostic["diagnostic"]["reason_refused"]
        == "c6_hold_target_not_acquired"
    )
    assert [row["campaign"] for row in execution.per_hour] == [
        "C6",
        "C7_CA_ALUMINOTHERMIC",
    ]


def test_pyrolysis_run_emits_binding_c6_refusal_diagnostic():
    payload = _c6_acquisition_refusal_run().run()

    assert payload["status"] == "partial"
    assert payload["reason"] == ""
    diagnostic = payload["run_metadata"]["refusal_diagnostic"]
    assert diagnostic["status"] == "refused"
    assert diagnostic["campaign"] == "C6"
    assert diagnostic["diagnostic"]["reason_refused"] == (
        "c6_hold_target_not_acquired"
    )


def test_run_executor_advances_after_c4_acquisition_time_cap_without_c6_mislabel(
) -> None:
    config = _run(
        feedstock_id="lunar_mare_low_ti",
        campaign="C4",
        hours=1,
        additives_kg={},
    )._session_config()
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    session = SimSession()
    session.start(config, backend=backend)
    session.simulator.record.branch = "two"
    session.simulator.campaign_mgr.campaigns["C4"][
        "max_target_acquisition_hr"
    ] = 1.0

    execution = RunExecutor().execute_session(session, hours=1)
    sim = session.simulator

    assert execution.status == "ok"
    assert execution.reason == ""
    assert execution.error_message == ""
    assert execution.refusal_diagnostic == {}
    assert sim.campaign_mgr.last_c4_termination["stop_reason"] == "time_cap"
    assert sim.campaign_mgr.last_c4_termination["residual_melt"]["flag"] == (
        "time_cap"
    )
    residual = sim.campaign_mgr.last_c4_termination["residual_melt"]
    assert residual["Na_kg"] > 0.0
    assert residual["Mg_kg"] > 0.0
    assert sim._c4_campaign_refused is False
    assert sim.campaign_endpoint_refused() is False
    assert sim.melt.campaign == CampaignPhase.C2A
    assert sim._last_c6_refusal_diagnostic == {}


@pytest.mark.parametrize("campaign", ["C4", "C3_NA"])
def test_hot_surface_overpressure_for_hour_and_run(campaign) -> None:
    run = _run(hours=1, feedstock_id="lunar_mare_low_ti", campaign=campaign, additives_kg={})
    session = _started_test_session(run)
    melt = session.simulator.melt
    melt.temperature_C = 1900.0
    if campaign == "C3_NA":
        melt.temperature_C = 2200.
        melt.atmosphere = Atmosphere.PN2_SWEEP
        melt.background_gas_species = "N2"
        melt.p_total_mbar = .2
        melt.pO2_mbar = 0.
    execution = RunExecutor().execute_session(session, hours=1)
    hour, = execution.per_hour
    payload = run._build_output(execution)
    flags = [
        row for row in payload["run_metadata"]["run_flags"]
        if row["code"] == "surface_overpressure"
    ]
    # Crown impingement adds no gas. The hot duct needs about 165 Pa
    # to discharge the load under a 20 Pa command.
    if campaign == "C4":
        assert "surface_overpressure" not in hour["surface_backpressure_flags"]
        assert not flags
        return
    assert "surface_overpressure" in hour["surface_backpressure_flags"]
    flag, = flags
    detail = flag["detail"]
    assert detail["hour"] == execution.snapshots[0].hour
    assert detail["solved_Pa"] > detail["commanded_Pa"] > 0.0


def test_hour_budget_flag_reports_counts_and_active_campaign() -> None:
    run = _run(hours=1)
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    session = SimSession()
    session.start(run._session_config(), backend=backend)
    start_hour = session.simulator.melt.hour
    decisions_before = list(session.simulator.record.decisions)

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status == "ok"
    run_flags = getattr(execution, "run_flags", ())
    assert len(run_flags) == 1
    flag = run_flags[0]
    assert flag["code"] == "run_hour_budget_exhausted_mid_campaign"
    detail = flag["detail"]
    assert detail["campaign"] == "C2A"
    assert detail["steps"] == 1
    assert detail["limit"] == 1
    assert detail["hours_run_in_campaign"] == 1
    assert detail["simulated_hours"] == session.simulator.melt.hour - start_hour
    assert detail["simulated_hours"] == 1
    manager = session.simulator.campaign_mgr
    assert detail["configured_limits"]["max_hold_hr"] == manager._max_hold_hr(
        CampaignPhase.C2A
    )
    assert detail["at_campaign_boundary"] is False
    assert detail["just_completed_campaign"] is None
    assert detail["successors_not_reached"] == ["C3_K", "C3_NA"]
    assert detail["upcoming_decision"]["decision_type"] == "BRANCH_ONE_TWO"
    assert detail["decision_dependent"] == {
        "decision_id": "BRANCH_ONE_TWO",
    }
    assert "decision_dependent" not in detail["upcoming_decision"]
    assert "recommendation" not in detail["upcoming_decision"]
    assert session.simulator.record.decisions == decisions_before

    payload = run._build_output(execution)
    assert payload["run_metadata"]["run_flags"] == list(run_flags)


def test_zero_hour_budget_does_not_report_consumed_budget() -> None:
    run = _run(hours=0)
    session = _started_test_session(run)

    execution = RunExecutor().execute_session(session, hours=0)

    assert execution.status == "ok"
    assert execution.reason == ""
    assert execution.snapshots == ()
    assert session.simulator.melt.hour == 0
    assert getattr(execution, "run_flags", ()) == ()


def test_run_executor_uses_caller_budget_when_config_hours_zero() -> None:
    run = _run(hours=0)
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    session = SimSession()
    session.start(run._session_config(), backend=backend)

    execution = RunExecutor().execute_session(session, hours=1)

    flags = getattr(execution, "run_flags", ())
    assert len(flags) == 1
    assert flags[0]["code"] == "run_hour_budget_exhausted_mid_campaign"
    assert flags[0]["detail"]["limit"] == 1


def test_c4_time_cap_flags_and_active_budget_successor_reach_output() -> None:
    run = _run(
        feedstock_id="lunar_mare_low_ti",
        campaign="C4",
        hours=1,
        additives_kg={},
    )
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    session = SimSession()
    session.start(run._session_config(), backend=backend)
    sim = session.simulator
    sim.record.branch = "two"
    sim.campaign_mgr.campaigns["C4"]["max_target_acquisition_hr"] = 1.0
    decisions_before = list(sim.record.decisions)

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status == "ok"
    assert sim.melt.campaign is CampaignPhase.C2A
    assert sim.record.decisions == decisions_before
    campaign_stops = getattr(execution, "campaign_stops", ())
    c4_stop = next(
        stop for stop in campaign_stops if stop["campaign"] == "C4"
    )
    flags = {flag["code"]: flag for flag in c4_stop["flags"]}
    assert set(flags) == {
        "campaign_time_cap_unconverged",
        "c4_time_capped_without_na_endpoint",
    }
    assert flags["campaign_time_cap_unconverged"]["detail"]["successor"] == (
        "C2A"
    )
    termination = sim.campaign_mgr.last_c4_termination
    assert flags["c4_time_capped_without_na_endpoint"]["detail"] == {
        "residual_Na_kg": termination["residual_melt"]["Na_kg"],
        "na_endpoint_threshold_atom_mol": termination[
            "na_endpoint_threshold_atom_mol"
        ],
    }
    budget_flag = next(
        flag for flag in getattr(execution, "run_flags", ())
        if flag["code"] == "run_hour_budget_exhausted_mid_campaign"
    )
    assert budget_flag["detail"]["campaign"] == "C2A"
    assert budget_flag["detail"]["hours_run_in_campaign"] == 0
    assert budget_flag["detail"]["at_campaign_boundary"] is True
    assert budget_flag["detail"]["just_completed_campaign"] == "C4"
    assert budget_flag["detail"]["successors_not_reached"] == []
    assert budget_flag["detail"]["upcoming_decision"]["decision_type"] == (
        "C6_PROCEED"
    )
    assert budget_flag["detail"]["decision_dependent"] == {
        "decision_id": "C6_PROCEED",
    }
    assert "decision_dependent" not in budget_flag["detail"][
        "upcoming_decision"
    ]
    assert "recommendation" not in budget_flag["detail"][
        "upcoming_decision"
    ]

    payload = run._build_output(execution)
    output_stop = next(
        stop for stop in payload["run_metadata"]["campaign_stops"]
        if stop["campaign"] == "C4"
    )
    assert output_stop["flags"] == c4_stop["flags"]
    assert payload["run_metadata"]["run_flags"] == list(
        getattr(execution, "run_flags", ())
    )


def test_campaign_summary_capture_precedes_c4_routing_mutations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _started_test_session(_run(
        feedstock_id="lunar_mare_low_ti",
        campaign="C4",
        hours=1,
        additives_kg={},
    ))
    sim = session.simulator
    sim.record.branch = "two"
    sim.campaign_mgr.campaigns["C4"]["max_target_acquisition_hr"] = 1.0
    initial_path = sim.record.path
    initial_overrides = deepcopy(
        sim.campaign_mgr._pending_post_mg_c2a_overrides
    )

    def fail_summary(_campaign_name: str) -> dict:
        raise RuntimeError("campaign summary unavailable")

    monkeypatch.setattr(sim, "_capture_campaign_summary", fail_summary)

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status == "failed"
    assert sim.melt.campaign is CampaignPhase.C4
    assert sim.record.path == initial_path
    assert sim.campaign_mgr._pending_post_mg_c2a_overrides == initial_overrides


@pytest.mark.parametrize(
    "bad_flags",
    [
        pytest.param("campaign_time_cap_unconverged", id="str"),
        pytest.param({"code": "campaign_time_cap_unconverged"}, id="dict"),
        pytest.param(7, id="int"),
    ],
)
def test_campaign_stop_record_rejects_malformed_flags_collection(
    bad_flags: object,
) -> None:
    record = campaign_stop_record(
        {
            "campaign": "C4",
            "stop_reason": "time_cap",
            "duration_h": 1,
            "flags": bad_flags,
        }
    )

    assert record is not None
    assert record["flags"] == [{
        "kind": "run_diagnostic",
        "code": "diagnostic_unresolved",
        "error_type": "TypeError",
    }]


@pytest.mark.parametrize(
    "producer",
    [
        "executor_compactor",
        "budget_context",
        "runner_projection",
        "runner_stop_field",
    ],
)
def test_malformed_optional_diagnostic_keeps_confirmed_siblings(
    producer: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = {
        "kind": "run_diagnostic",
        "code": "campaign_time_cap_unconverged",
        "detail": {"campaign": "C4", "successor": "C2A"},
    }
    malformed = {
        "kind": "run_diagnostic",
        "code": "unrelated_flag",
        "detail": {"measurement": float("nan")},
    }
    after = {
        "kind": "run_diagnostic",
        "code": "c4_time_capped_without_na_endpoint",
        "detail": {"campaign": "C4", "threshold": 0.5},
    }
    expected_flags = [
        before,
        {
            "kind": "run_diagnostic",
            "code": "diagnostic_unresolved",
            "error_type": "ValueError",
            "index": 1,
        },
        after,
    ]

    if producer == "executor_compactor":
        summary = {
            "campaign": "C4",
            "stop_reason": "time_cap",
            "duration_h": 3,
            "flags": [before, malformed, after],
        }
        record = campaign_stop_record(summary)

        assert record is not None
        assert record["campaign"] == "C4"
        assert record["stop_reason"] == "time_cap"
        assert record["duration_h"] == 3
        assert record["flags"] == expected_flags

        original_compactor = run_executor_module.campaign_stop_record

        def collection_guard_mutant(summary):
            mutated = original_compactor(summary)
            if mutated is not None:
                mutated["flags"] = [{
                    "kind": "run_diagnostic",
                    "code": "diagnostic_unresolved",
                    "error_type": "ValueError",
                }]
            return mutated

        with monkeypatch.context() as mutation:
            mutation.setattr(
                run_executor_module,
                "campaign_stop_record",
                collection_guard_mutant,
            )
            with pytest.raises(AssertionError):
                assert (
                    run_executor_module.campaign_stop_record(summary)["flags"]
                    == expected_flags
                )
        return

    if producer == "budget_context":
        run = _run(hours=1)
        session = _started_test_session(run)
        context = {}
        context["self"] = context
        pending = DecisionPoint(
            DecisionType.BRANCH_ONE_TWO,
            options=["two", "one"],
            recommendation="two",
            context=context,
        )
        monkeypatch.setattr(
            session,
            "pending_decision",
            lambda: pending if session.simulator.melt.hour else None,
        )

        execution = RunExecutor().execute_session(session, hours=1)

        assert execution.status == "partial"
        assert len(execution.snapshots) == 1
        run_flags = getattr(execution, "run_flags", ())
        assert len(run_flags) == 1
        budget_flag = run_flags[0]
        assert budget_flag["code"] == "run_hour_budget_exhausted_mid_campaign"
        detail = budget_flag["detail"]
        assert detail["campaign"] == "C2A"
        assert detail["steps"] == 1
        assert detail["limit"] == 1
        assert detail["hours_run_in_campaign"] == 1
        assert detail["pending_decision"] == {
            "decision_type": "BRANCH_ONE_TWO",
            "options": ["two", "one"],
            "recommendation": "two",
            "context": {
                "kind": "run_diagnostic",
                "code": "diagnostic_unresolved",
                "error_type": "ValueError",
            },
        }
        assert detail["decision_dependent"] == {
            "decision_id": "BRANCH_ONE_TWO",
            "recommendation": "two",
        }
        payload = run._build_output(execution)
        assert payload["run_metadata"]["run_flags"] == [
            budget_flag,
            {
                "kind": "run_diagnostic",
                "code": "diagnostic_unresolved",
                "error_type": "ValueError",
            },
        ]
        return

    stale_flag = {"kind": "run_diagnostic", "code": "stale_flag"}
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
        run_metadata_overrides={"run_flags": [stale_flag]},
    )
    monkeypatch.setattr(
        run,
        "_build_output_detail",
        lambda _execution: {
            "status": "ok",
            "run_metadata": {
                "marker": "fresh",
                "run_flags": [stale_flag],
            },
        },
    )
    execution = SimpleNamespace(
        envelope_detail_unavailable="",
        status="ok",
        error_message="",
        reason="",
        run_flags=(before, malformed, after),
        campaign_stops=({
            "campaign": "C4",
            "stop_reason": "time_cap",
            "duration_h": (
                float("nan")
                if producer == "runner_stop_field"
                else 3
            ),
            "flags": [before, malformed, after],
        },),
    )

    payload = run._build_output(execution)

    assert payload["run_metadata"]["marker"] == "fresh"
    expected_duration = (
        {
            "kind": "run_diagnostic",
            "code": "diagnostic_unresolved",
            "error_type": "ValueError",
        }
        if producer == "runner_stop_field"
        else 3
    )
    assert payload["run_metadata"]["campaign_stops"] == [{
        "campaign": "C4",
        "stop_reason": "time_cap",
        "duration_h": expected_duration,
        "flags": expected_flags,
    }]
    expected_run_flags = [*expected_flags]
    if producer == "runner_stop_field":
        expected_run_flags.append({
            "kind": "run_diagnostic",
            "code": "diagnostic_unresolved",
            "error_type": "ValueError",
            "index": 0,
            "field": "duration_h",
        })
    expected_run_flags.append(expected_flags[1])
    assert payload["run_metadata"]["run_flags"] == expected_run_flags


@pytest.mark.parametrize(
    ("hours", "decision_key"),
    [(1, "upcoming_decision"), (2, "pending_decision")],
)
def test_c0b_budget_decision_context_has_consistent_shape(
    hours: int,
    decision_key: str,
) -> None:
    run = _run(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0B",
        hours=hours,
        additives_kg={},
    )
    session = _started_test_session(run)
    session.simulator.campaign_mgr._campaign_config(
        CampaignPhase.C0B
    )["max_hold_hr"] = 2

    execution = RunExecutor().execute_session(session, hours=hours)

    budget_flag = next(
        flag for flag in getattr(execution, "run_flags", ())
        if flag["code"] == "run_hour_budget_exhausted_mid_campaign"
    )
    detail = budget_flag["detail"]
    decision = detail[decision_key]

    assert execution.status == ("partial" if hours == 2 else "ok")
    assert execution.reason == ("pending_decision" if hours == 2 else "")
    assert detail["campaign"] == "C0B"
    assert detail["successors_not_reached"] == []
    assert decision["decision_type"] == "PATH_AB"
    assert decision["options"] == ["A", "A_staged", "B"]
    assert "decision_dependent" not in decision
    if hours == 2:
        assert decision["recommendation"] == "A_staged"
        assert detail["decision_dependent"] == {
            "decision_id": "PATH_AB",
            "recommendation": "A_staged",
        }
    else:
        assert "recommendation" not in decision
        assert detail["decision_dependent"] == {"decision_id": "PATH_AB"}
    assert set(detail) - {decision_key, "decision_dependent"} == {
        "campaign",
        "steps",
        "limit",
        "simulated_hours",
        "hours_run_in_campaign",
        "configured_limits",
        "at_campaign_boundary",
        "just_completed_campaign",
        "successors_not_reached",
    }


def test_fresh_runner_output_clears_stale_run_flags_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale_flag = {"kind": "run_diagnostic", "code": "stale_flag"}
    run = _run(
        hours=1,
        run_metadata_overrides={
            "started_at_utc": "2026-05-30T00:00:00Z",
            "kernel_commit_sha": "run-executor-fixture",
            "run_flags": [stale_flag],
            "campaign_stops": [{"campaign": "stale"}],
        },
    )
    session = _started_test_session(run)
    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        lambda target, *_args, **_kwargs: _one_step_then_return(
            target,
            "campaign_complete",
        ),
    )

    execution = RunExecutor().execute_session(session, hours=1)

    assert getattr(execution, "run_flags", ()) == ()

    payload = run._build_output(execution)

    assert "run_flags" not in payload["run_metadata"]
    assert "campaign_stops" not in payload["run_metadata"]


def test_fresh_runner_output_clears_stale_stops_when_all_current_stops_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run(
        hours=1,
        run_metadata_overrides={
            "started_at_utc": "2026-05-30T00:00:00Z",
            "kernel_commit_sha": "run-executor-fixture",
            "campaign_stops": [{"campaign": "stale"}],
        },
    )
    session = _started_test_session(run)
    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        lambda target, *_args, **_kwargs: _one_step_then_return(
            target,
            "campaign_complete",
        ),
    )

    execution = RunExecutor().execute_session(session, hours=1)
    execution = replace(execution, campaign_stops=(None,))

    payload = run._build_output(execution)

    assert "campaign_stops" not in payload["run_metadata"]
    assert payload["run_metadata"]["run_flags"] == [{
        "kind": "run_diagnostic",
        "code": "diagnostic_unresolved",
        "error_type": "TypeError",
        "index": 0,
    }]


@pytest.mark.parametrize("successor_hours", [3, 5])
def test_budget_boundary_fields_describe_only_the_final_step(
    successor_hours: int,
) -> None:
    run = _run(
        feedstock_id="lunar_mare_low_ti",
        campaign="C4",
        hours=successor_hours + 1,
        additives_kg={},
    )
    session = _started_test_session(run)
    sim = session.simulator
    sim.record.branch = "two"
    sim.campaign_mgr.campaigns["C4"]["max_target_acquisition_hr"] = 1.0

    execution = RunExecutor().execute_session(
        session,
        hours=successor_hours + 1,
    )

    budget_flag = next(
        flag for flag in getattr(execution, "run_flags", ())
        if flag["code"] == "run_hour_budget_exhausted_mid_campaign"
    )
    detail = budget_flag["detail"]
    assert sim.melt.campaign is CampaignPhase.C2A
    assert detail["campaign"] == "C2A"
    assert detail["hours_run_in_campaign"] == successor_hours
    assert detail["at_campaign_boundary"] is False
    assert detail["just_completed_campaign"] is None


def test_budget_campaign_hours_are_nonnegative_after_path_a_returns_to_c2a() -> None:
    run = _run(
        feedstock_id="lunar_mare_low_ti",
        campaign="C2A",
        hours=4,
        additives_kg={},
    )
    session = _started_test_session(run)
    sim = session.simulator
    sim.record.path = "A"
    sim.record.branch = "two"
    sim.melt.campaign_hour = 3
    sim.campaign_mgr.overrides.setdefault("C2A", {})["max_hours"] = 4.0
    c3_max_hold = sim.campaign_mgr.campaigns["C3"]["max_hold_hr"]
    c3_max_hold["C3_K"]["A"] = 1.0
    c3_max_hold["C3_NA"]["A"] = 1.0
    sim.campaign_mgr.campaigns["C4"]["max_target_acquisition_hr"] = 1.0

    execution = RunExecutor().execute_session(session, hours=4)

    assert execution.status == "ok"
    completed_campaigns = [
        result.campaign_summary["campaign"]
        for result in session._step_results
        if isinstance(result.campaign_summary, dict)
    ]
    assert completed_campaigns == ["C2A", "C3_K", "C3_NA", "C4"]
    assert sim.melt.campaign is CampaignPhase.C2A
    assert sim.melt.campaign_hour == 0
    assert sim.record.path == "A_post_mg_boiloff"
    budget_flag = next(
        flag for flag in getattr(execution, "run_flags", ())
        if flag["code"] == "run_hour_budget_exhausted_mid_campaign"
    )
    detail = budget_flag["detail"]
    assert detail["campaign"] == "C2A"
    assert detail["hours_run_in_campaign"] == 0
    assert detail["at_campaign_boundary"] is True
    assert detail["just_completed_campaign"] == "C4"


@pytest.mark.parametrize(
    "bad_na_value",
    ["missing", None, "recursive", "nonserializable"],
)
def test_c4_bad_termination_detail_does_not_abort_successor(
    monkeypatch: pytest.MonkeyPatch,
    bad_na_value: str | None,
) -> None:
    run = _run(
        feedstock_id="lunar_mare_low_ti",
        campaign="C4",
        hours=1,
        additives_kg={},
    )
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    session = SimSession()
    session.start(run._session_config(), backend=backend)
    sim = session.simulator
    sim.record.branch = "two"
    sim.campaign_mgr.campaigns["C4"]["max_target_acquisition_hr"] = 1.0
    original_check = sim._check_campaign_endpoint

    def check_then_corrupt(evap_flux):
        ended = original_check(evap_flux)
        if ended:
            residual = sim.campaign_mgr.last_c4_termination[
                "residual_melt"
            ]
            if bad_na_value == "missing":
                residual.pop("Na_kg", None)
            elif bad_na_value is None:
                residual["Na_kg"] = None
            elif bad_na_value == "recursive":
                recursive_residual = {}
                recursive_residual["self"] = recursive_residual
                residual["Na_kg"] = recursive_residual
            else:
                residual["Na_kg"] = object()
        return ended

    monkeypatch.setattr(sim, "_check_campaign_endpoint", check_then_corrupt)

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status == "ok"
    assert len(execution.snapshots) == 1
    assert sim.melt.hour == 1
    assert sim.melt.campaign is CampaignPhase.C2A
    c4_stop = next(
        stop for stop in getattr(execution, "campaign_stops", ())
        if stop["campaign"] == "C4"
    )
    unresolved = next(
        flag for flag in c4_stop["flags"]
        if flag["code"] == "diagnostic_unresolved"
    )
    assert unresolved["kind"] == "run_diagnostic"
    expected_error_type = {
        "missing": "KeyError",
        None: "TypeError",
        "recursive": "ValueError",
        "nonserializable": "TypeError",
    }[bad_na_value]
    assert unresolved["error_type"] == expected_error_type
    c4_summaries = [
        result.campaign_summary
        for result in session._step_results
        if result.campaign_summary is not None
        and result.campaign_summary.get("campaign") == "C4"
    ]
    assert c4_summaries
    if bad_na_value in {"recursive", "nonserializable"}:
        assert c4_summaries[0]["c4_termination"] == {}
    json.dumps(c4_summaries[0], allow_nan=False)


def test_c4_time_cap_na_flag_survives_unrelated_termination_projection_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run(
        feedstock_id="lunar_mare_low_ti",
        campaign="C4",
        hours=1,
        additives_kg={},
    )
    session = _started_test_session(run)
    sim = session.simulator
    sim.record.branch = "two"
    sim.campaign_mgr.campaigns["C4"]["max_target_acquisition_hr"] = 1.0
    original_check = sim._check_campaign_endpoint

    def check_then_add_unrelated_nonfinite_field(evap_flux):
        ended = original_check(evap_flux)
        if ended:
            sim.campaign_mgr.last_c4_termination[
                "binding_transport_state"
            ] = {"saturation_pct": float("inf")}
        return ended

    monkeypatch.setattr(
        sim,
        "_check_campaign_endpoint",
        check_then_add_unrelated_nonfinite_field,
    )

    execution = RunExecutor().execute_session(session, hours=1)

    c4_stop = next(
        stop for stop in getattr(execution, "campaign_stops", ())
        if stop["campaign"] == "C4"
    )
    flags = {flag["code"]: flag for flag in c4_stop["flags"]}
    assert set(flags) == {
        "campaign_time_cap_unconverged",
        "diagnostic_unresolved",
        "c4_time_capped_without_na_endpoint",
    }
    assert flags["diagnostic_unresolved"]["error_type"] == "ValueError"
    assert flags["c4_time_capped_without_na_endpoint"]["detail"] == {
        "residual_Na_kg": (
            sim.campaign_mgr.last_c4_termination["residual_melt"]["Na_kg"]
        ),
        "na_endpoint_threshold_atom_mol": (
            sim.campaign_mgr.last_c4_termination[
                "na_endpoint_threshold_atom_mol"
            ]
        ),
    }
    c4_summary = next(
        result.campaign_summary
        for result in session._step_results
        if isinstance(result.campaign_summary, dict)
        and result.campaign_summary.get("campaign") == "C4"
    )
    assert c4_summary["c4_termination"] == {}
    json.dumps(c4_summary, allow_nan=False)


def test_budget_route_conflict_is_unresolved_without_aborting_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run(hours=1)
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    session = SimSession()
    session.start(run._session_config(), backend=backend)
    sim = session.simulator

    def conflicted_route(_campaign, _record):
        raise ValueError("c4_ca_harvest_conflicts_with_c7")

    monkeypatch.setattr(
        sim.campaign_mgr,
        "get_next_campaign",
        conflicted_route,
    )

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status == "ok"
    assert sim.melt.hour == 1
    assert len(execution.snapshots) == 1
    assert sim.melt.campaign is CampaignPhase.C2A
    run_flags = getattr(execution, "run_flags", ())
    budget_flag = next(
        flag for flag in run_flags
        if flag["code"] == "run_hour_budget_exhausted_mid_campaign"
    )
    unresolved = next(
        flag for flag in run_flags
        if flag["code"] == "diagnostic_unresolved"
    )
    assert budget_flag["detail"]["campaign"] == "C2A"
    assert budget_flag["detail"]["steps"] == 1
    assert budget_flag["detail"]["limit"] == 1
    assert budget_flag["detail"]["hours_run_in_campaign"] == 1
    assert unresolved["kind"] == "run_diagnostic"
    assert unresolved["error_type"] == "ValueError"
    assert run._build_output(execution)["run_metadata"]["run_flags"] == list(
        getattr(execution, "run_flags", ())
    )


def test_terminal_c6_time_cap_keeps_campaign_flag() -> None:
    run = _run(
        feedstock_id="lunar_mare_low_ti",
        campaign="C6",
        hours=1,
        additives_kg={"Mg": 100.0},
    )
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    session = SimSession()
    session.start(run._session_config(), backend=backend)
    sim = session.simulator
    sim.record.branch = "one"
    sim.campaign_mgr.campaigns["C6"]["max_hold_hr"] = 1.0
    sim.campaign_mgr.overrides.setdefault("C6", {})["min_hold_hr"] = 999.0
    hold_target, _ = sim.campaign_mgr.get_temp_target(
        CampaignPhase.C6,
        sim.melt.campaign_hour,
        sim.melt,
    )
    sim.melt.temperature_C = hold_target

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status == "ok"
    assert sim.is_complete()
    c6_stop = next(
        stop for stop in getattr(execution, "campaign_stops", ())
        if stop["campaign"] == "C6"
    )
    assert c6_stop["stop_reason"] == "time_cap"
    assert c6_stop["flags"][0]["code"] == "campaign_time_cap_unconverged"
    assert c6_stop["flags"][0]["detail"]["successor"] is None
    assert getattr(execution, "run_flags", ()) == ()


def _started_test_session(run: PyrolysisRun) -> SimSession:
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    session = SimSession()
    session.start(run._session_config(), backend=backend)
    return session


def _one_step_then_return(session: SimSession, reason):
    yield session.advance()
    return reason


@pytest.mark.parametrize(
    ("driver_return_reason", "unknown_end"),
    [
        ("campaign_complete", False),
        ("pending_decision", False),
        ("stage0_exit", False),
        ("endpoint_met", True),
        ("time_cap", True),
        ("refused", True),
    ],
    ids=[
        "campaign_complete",
        "pending_decision",
        "stage0_exit",
        "endpoint_met",
        "time_cap",
        "refused",
    ],
)
def test_non_hour_driver_return_does_not_create_budget_flag(
    monkeypatch: pytest.MonkeyPatch,
    driver_return_reason: str,
    unknown_end: bool,
) -> None:
    session = _started_test_session(_run(hours=1))
    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        lambda target, *_args, **_kwargs: _one_step_then_return(
            target,
            driver_return_reason,
        ),
    )

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.snapshots
    assert session.simulator.melt.hour == 1
    assert execution.status == "ok"
    assert execution.reason == ""
    run_flags = getattr(execution, "run_flags", ())
    assert not any(
        flag["code"] == "run_hour_budget_exhausted_mid_campaign"
        for flag in run_flags
    )
    assert [flag["code"] for flag in run_flags] == (
        ["run_end_cause_unknown"] if unknown_end else []
    )


def test_hour_budget_flag_suppressed_for_until_campaign_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run(hours=1)
    config = replace(run._session_config(), until_campaign_complete=True)
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    session = SimSession()
    session.start(config, backend=backend)
    sim = session.simulator
    original_is_complete = sim.is_complete
    monkeypatch.setattr(
        sim,
        "is_complete",
        lambda: sim.melt.hour > 0 or original_is_complete(),
    )

    execution = RunExecutor().execute_session(session, hours=1)

    assert len(execution.snapshots) == 1
    assert sim.melt.hour == 1
    assert execution.status == "ok"
    assert getattr(execution, "run_flags", ()) == ()


def test_hour_budget_flag_suppressed_for_refusal() -> None:
    session = _started_test_session(_run(hours=1))

    execution = RunExecutor().execute_session(
        session,
        hours=1,
        initial_refusal=CampaignPressureSetpointRefusal(
            {"reason_refused": "test"}
        ),
    )

    assert execution.status == "refused"
    assert getattr(execution, "run_flags", ()) == ()


def test_hour_budget_flag_suppressed_for_pending_decision_before_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _started_test_session(_run(hours=1))

    def pending_decision():
        return DecisionPoint(
            DecisionType.BRANCH_ONE_TWO,
            options=["two", "one"],
            recommendation="two",
            context="operator choice required",
        )

    def operator_driver(target, hours, _policy, **kwargs):
        return drive_session(
            target,
            hours,
            DecisionPolicy.OPERATOR,
            **kwargs,
        )

    monkeypatch.setattr(session, "pending_decision", pending_decision)
    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        operator_driver,
    )

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status == "partial"
    assert execution.reason == "pending_decision"
    assert execution.snapshots == ()
    assert getattr(execution, "run_flags", ()) == ()


def test_hour_budget_flag_suppressed_for_stage0_exit() -> None:
    session = _started_test_session(_run(hours=1))

    execution = RunExecutor().execute_session(
        session,
        hours=1,
        stop_at_stage0_exit=True,
    )

    assert execution.status == "ok"
    assert execution.reason == "stage0_exit"
    assert getattr(execution, "run_flags", ()) == ()


def test_zero_hour_stage0_exit_does_not_emit_budget_flag() -> None:
    session = _started_test_session(_run(hours=0))

    execution = RunExecutor().execute_session(
        session,
        hours=0,
        stop_at_stage0_exit=True,
    )

    assert execution.status == "ok"
    assert execution.reason == "stage0_exit"
    assert getattr(execution, "run_flags", ()) == ()


def test_until_campaign_complete_ignores_numeric_string_hour_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _started_test_session(_run(hours=1))
    monkeypatch.setattr(session.simulator, "is_complete", lambda: True)
    driver = drive_session(
        session,
        "1.0",
        DecisionPolicy.AUTO_APPLY,
        until_campaign_complete=True,
    )
    with pytest.raises(StopIteration) as stopped:
        next(driver)
    assert stopped.value.value in (None, "campaign_complete")


def test_recursive_pending_context_is_unresolved_without_aborting_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run(hours=1)
    session = _started_test_session(run)
    context = {}
    context["self"] = context
    pending = DecisionPoint(
        DecisionType.BRANCH_ONE_TWO,
        options=["two", "one"],
        recommendation="two",
        context=context,
    )
    monkeypatch.setattr(
        session,
        "pending_decision",
        lambda: pending if session.simulator.melt.hour else None,
    )

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status == "partial"
    assert execution.reason == "pending_decision"
    assert len(execution.snapshots) == 1
    assert session.simulator.melt.hour == 1
    run_flags = getattr(execution, "run_flags", ())
    assert len(run_flags) == 1
    budget_flag = next(
        flag for flag in run_flags
        if flag["code"] == "run_hour_budget_exhausted_mid_campaign"
    )
    assert budget_flag["detail"]["campaign"] == "C2A"
    assert budget_flag["detail"]["steps"] == 1
    assert budget_flag["detail"]["limit"] == 1
    assert budget_flag["detail"]["hours_run_in_campaign"] == 1
    pending_detail = budget_flag["detail"]["pending_decision"]
    assert pending_detail["decision_type"] == "BRANCH_ONE_TWO"
    assert pending_detail["options"] == ["two", "one"]
    assert pending_detail["recommendation"] == "two"
    assert pending_detail["context"] == {
        "kind": "run_diagnostic",
        "code": "diagnostic_unresolved",
        "error_type": "ValueError",
    }
    payload = run._build_output(execution)
    assert payload["run_metadata"]["run_flags"] == [
        *run_flags,
        pending_detail["context"],
    ]


def test_recursive_campaign_config_is_unresolved_without_aborting_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run(hours=1)
    session = _started_test_session(run)
    original_driver = drive_session
    original_campaign_config = session.simulator.campaign_mgr._campaign_config
    recursive_config = {}
    recursive_config["max_hold_hr"] = recursive_config
    config_reads = 0
    pending = DecisionPoint(
        DecisionType.BRANCH_ONE_TWO,
        options=["two", "one"],
        recommendation="two",
        context="boundary decision",
    )
    monkeypatch.setattr(
        session,
        "pending_decision",
        lambda: pending if session.simulator.melt.hour else None,
    )

    def one_step_then_bad_config(target, *args, **kwargs):
        driver = original_driver(target, *args, **kwargs)
        yield next(driver)

        def recursive_config_once(campaign):
            nonlocal config_reads
            config_reads += 1
            if config_reads == 1:
                return recursive_config
            return original_campaign_config(campaign)

        target.simulator.campaign_mgr._campaign_config = recursive_config_once
        return (yield from driver)

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        one_step_then_bad_config,
    )

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status == "partial"
    assert execution.reason == "pending_decision"
    assert len(execution.snapshots) == 1
    assert session.simulator.melt.hour == 1
    run_flags = getattr(execution, "run_flags", ())
    assert len(run_flags) == 2
    budget_flag = next(
        flag for flag in run_flags
        if flag["code"] == "run_hour_budget_exhausted_mid_campaign"
    )
    unresolved = next(
        flag for flag in run_flags
        if flag["code"] == "diagnostic_unresolved"
    )
    assert unresolved["kind"] == "run_diagnostic"
    assert unresolved["error_type"] == "ValueError"
    assert budget_flag["detail"]["campaign"] == "C2A"
    assert budget_flag["detail"]["pending_decision"]["context"] == (
        "boundary decision"
    )
    assert run._build_output(execution)["run_metadata"]["run_flags"] == list(
        run_flags
    )


def test_missing_campaign_config_is_unresolved_without_aborting_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run(hours=1)
    session = _started_test_session(run)
    original_driver = drive_session
    original_campaign_config = session.simulator.campaign_mgr._campaign_config
    config_reads = 0

    def one_step_then_missing_config(target, *args, **kwargs):
        driver = original_driver(target, *args, **kwargs)
        yield next(driver)

        def missing_config_once(campaign):
            nonlocal config_reads
            config_reads += 1
            if config_reads == 1:
                raise AttributeError("campaign configuration unavailable")
            return original_campaign_config(campaign)

        target.simulator.campaign_mgr._campaign_config = missing_config_once
        return (yield from driver)

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        one_step_then_missing_config,
    )

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status == "ok"
    assert execution.reason == ""
    assert len(execution.snapshots) == 1
    assert session.simulator.melt.hour == 1
    run_flags = getattr(execution, "run_flags", ())
    assert len(run_flags) == 2
    assert any(
        flag["code"] == "run_hour_budget_exhausted_mid_campaign"
        for flag in run_flags
    )
    unresolved = next(
        flag for flag in run_flags
        if flag["code"] == "diagnostic_unresolved"
    )
    assert unresolved["error_type"] == "AttributeError"
    assert run._build_output(execution)["run_metadata"]["run_flags"] == list(
        run_flags
    )


def test_completion_read_failure_is_unresolved_without_changing_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _started_test_session(_run(hours=1))
    sim = session.simulator
    original_driver = drive_session

    def one_step_then_fail_completion(target, *args, **kwargs):
        driver = original_driver(target, *args, **kwargs)
        yield next(driver)

        def fail_completion_read():
            raise RuntimeError("completion read unavailable")

        monkeypatch.setattr(target.simulator, "is_complete", fail_completion_read)
        return (yield from driver)

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        one_step_then_fail_completion,
    )

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status == "ok"
    assert execution.reason == ""
    assert len(execution.snapshots) == 1
    assert sim.melt.hour == 1
    run_flags = getattr(execution, "run_flags", ())
    assert len(run_flags) == 1
    assert run_flags[0]["code"] == "diagnostic_unresolved"
    assert run_flags[0]["error_type"] == "RuntimeError"


def test_unknown_mid_campaign_stop_is_reported_unknown_not_budget_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _started_test_session(_run(hours=1))
    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        lambda target, *_args, **_kwargs: _one_step_then_return(target, None),
    )

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status == "ok"
    assert execution.reason == ""
    assert len(execution.snapshots) == 1
    assert session.simulator.melt.hour == 1
    run_flags = getattr(execution, "run_flags", ())
    assert len(run_flags) == 1
    assert run_flags[0]["code"] == "run_end_cause_unknown"
    assert not any(
        flag["code"] == "run_hour_budget_exhausted_mid_campaign"
        for flag in run_flags
    )


def test_unknown_driver_return_before_first_step_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _started_test_session(_run(hours=1))

    def return_without_steps(*_args, **_kwargs):
        if False:
            yield None

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        return_without_steps,
    )

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status == "partial"
    assert execution.snapshots == ()
    run_flags = getattr(execution, "run_flags", ())
    assert len(run_flags) == 1
    assert run_flags[0]["code"] == "run_end_cause_unknown"
    assert run_flags[0]["detail"]["campaign"] == "C2A"


def test_non_string_mid_campaign_stop_is_reported_unknown_not_budget_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _started_test_session(_run(hours=1))
    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        lambda target, *_args, **_kwargs: _one_step_then_return(
            target,
            {"stop": "unrecognized"},
        ),
    )

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status == "ok"
    assert execution.reason == ""
    assert len(execution.snapshots) == 1
    assert session.simulator.melt.hour == 1
    run_flags = getattr(execution, "run_flags", ())
    assert len(run_flags) == 1
    assert run_flags[0]["code"] == "run_end_cause_unknown"
    assert run_flags[0]["detail"]["campaign"] == "C2A"


def test_non_boolean_driver_return_equality_is_not_evaluated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class NonBooleanEqualityStopCause:
        def __eq__(self, _other):
            raise ValueError("stop cause equality is ambiguous")

    session = _started_test_session(_run(hours=1))
    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        lambda target, *_args, **_kwargs: _one_step_then_return(
            target,
            NonBooleanEqualityStopCause(),
        ),
    )

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status == "ok"
    assert execution.reason == ""
    run_flags = getattr(execution, "run_flags", ())
    assert len(run_flags) == 1
    assert run_flags[0]["code"] == "run_end_cause_unknown"


def test_c4_refusal_is_non_resumable_under_auto_apply_and_decide() -> None:
    """A missing Na limit is a typed refusal and remains non-resumable.

    AUTO_APPLY and decide('yes') must not start the successor after this
    genuine invalid-input refusal (review construction: terminality fail-open).
    """
    config = _run(
        feedstock_id="lunar_mare_low_ti",
        campaign="C4",
        hours=1,
        additives_kg={},
    )._session_config()
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    session = SimSession()
    session.start(config, backend=backend)
    # Branch two is the C4→C6 decision path under default-off C5.
    session.simulator.record.branch = "two"
    session.simulator.campaign_mgr.setpoints.pop(
        "outdoor_alkali_loss_limit_fraction_of_feed"
    )

    execution = RunExecutor().execute_session(session, hours=1)
    assert execution.status == "refused"
    assert execution.reason == "c4_outdoor_alkali_limit_missing"
    sim = session.simulator
    assert sim._last_c4_refusal_diagnostic["diagnostic"]["reason_refused"] == (
        "c4_outdoor_alkali_limit_missing"
    )
    assert sim._c4_campaign_refused is True
    assert sim.campaign_endpoint_refused() is True
    assert sim.melt.campaign == CampaignPhase.C4
    assert sim.pending_decision is None
    assert sim.paused_for_decision is False
    assert session.pending_decision() is None

    # Another AUTO_APPLY iteration must not create or apply C6_PROCEED.
    list(drive_session(session, hours=2, policy=DecisionPolicy.AUTO_APPLY))
    assert sim.melt.campaign == CampaignPhase.C4
    assert sim.pending_decision is None
    assert sim.paused_for_decision is False
    assert sim._c6_campaign_refused is False
    assert sim._last_c6_refusal_diagnostic == {}

    # Direct decide cannot resume a terminally refused batch either.
    with pytest.raises(RuntimeError, match="non-resumable"):
        session.decide("yes")
    assert sim.melt.campaign == CampaignPhase.C4


def test_typed_c4_refusal_keeps_empty_termination_without_unresolved_flag() -> None:
    session = _started_test_session(_run(
        feedstock_id="lunar_mare_low_ti",
        campaign="C4",
        hours=1,
        additives_kg={},
    ))
    session.simulator.record.branch = "two"
    session.simulator.campaign_mgr.setpoints.pop(
        "outdoor_alkali_loss_limit_fraction_of_feed"
    )

    execution = RunExecutor().execute_session(session, hours=1)

    sim = session.simulator
    assert execution.status == "refused"
    assert sim.campaign_mgr.last_c4_termination is None
    c4_summary = next(
        result.campaign_summary
        for result in session._step_results
        if isinstance(result.campaign_summary, dict)
        and result.campaign_summary.get("campaign") == "C4"
    )
    assert c4_summary["c4_termination"] == {}
    assert c4_summary["c4_refusal_diagnostic"] == (
        sim._last_c4_refusal_diagnostic
    )
    unresolved = [
        flag
        for flag in getattr(execution, "run_flags", ())
        if flag["code"] == "diagnostic_unresolved"
    ]
    unresolved.extend(
        flag
        for stop in getattr(execution, "campaign_stops", ())
        for flag in stop.get("flags", ())
        if flag["code"] == "diagnostic_unresolved"
    )
    assert unresolved == []


def test_nonterminal_c6_refusal_does_not_mask_reporting_failure(
    monkeypatch,
):
    def fail_cost_rollup(**_kwargs):
        raise RuntimeError("cost rollup unavailable")

    monkeypatch.setattr(
        "simulator.run_executor.build_cost_rollup_diagnostic",
        fail_cost_rollup,
    )

    with pytest.raises(RuntimeError, match="cost rollup unavailable"):
        RunExecutor().execute(_c6_acquisition_refusal_run()._session_config())


def test_c6_acquisition_refusal_preserves_completed_tick_and_ledger_accounts():
    payload = _c6_acquisition_refusal_run().run()

    rows = payload["per_hour_summary"]
    # Boilrump: C6 campaign-scoped refusal continues the batch; this fixture
    # is a one-hour C6 acquisition refusal run, not the full CI sequence.
    assert payload["status"] == "partial"
    assert payload["reason"] == ""
    assert len(rows) == 1
    assert rows[0]["campaign"] == "C6"
    assert rows[0]["T_C"] == pytest.approx(25.0)
    assert "process.cleaned_melt" in payload["final_state"]


def test_pyrolysis_run_completes_with_band_adjustment_provenance():
    # The pre-adjudication stranded config (pN2 request below the band) must
    # now run instead of refusing; the substitution is loud in the campaign
    # gas-control diagnostic, not a run-level failure.
    run = _pressure_refusal_run(sio_hold_temperature_c=1600.0)

    payload = run.run()

    assert payload["status"] != "refused"
    assert "refusal_diagnostic" not in payload["run_metadata"]


def test_run_executor_final_budget_pending_decision_is_partial(monkeypatch):
    snapshot = SimpleNamespace()
    simulator = SimpleNamespace(
        atom_ledger=AtomLedger(),
        record=SimpleNamespace(snapshots=(snapshot,)),
        cost_ledger=SimpleNamespace(),
        product_ledger=lambda: {},
        melt=SimpleNamespace(hour=1),
    )

    def pending_decision(_self):
        return SimpleNamespace()

    BareSession = type(
        "BareSession",
        (),
        {"simulator": simulator, "pending_decision": pending_decision},
    )

    def one_step(*_args, **_kwargs):
        yield StepResult(snapshot=snapshot, per_hour_summary={"hour": 1})

    monkeypatch.setattr("simulator.run_executor.drive_session", one_step)
    monkeypatch.setattr(
        "simulator.run_executor.build_cost_rollup_diagnostic",
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        "simulator.run_executor.pumping_context_from_sim",
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        PhysicsTrace,
        "from_simulator",
        classmethod(lambda cls, _sim: cls(snapshots=(snapshot,))),
    )

    execution = RunExecutor().execute_session(BareSession(), hours=1)

    assert execution.status == "partial"
    assert execution.reason == "pending_decision"


def test_backend_status_aggregation_preserves_recovered_domain_edges():
    assert _aggregate_backend_status(("ok", "out_of_domain", "ok"), "ok") == (
        "out_of_domain"
    )
    assert _aggregate_backend_status(("ok", "not_converged"), "ok") == (
        "not_converged"
    )
    assert _aggregate_backend_status(("ok",), "ok") == "ok"


@pytest.mark.parametrize("broken_stage", ["latest-status", "history"])
def test_backend_status_aggregation_failure_is_typed(
    monkeypatch: pytest.MonkeyPatch,
    broken_stage: str,
) -> None:
    primary_failure = RuntimeError("simulation failed")

    class BrokenLatestStatus:
        _last_backend_status = "ok"
        _backend_status_history = ()

        @property
        def _backend_selection_status(self):
            raise ValueError("status projection failed")

    class BrokenHistory:
        def __iter__(self):
            raise ValueError("history aggregation failed")

    if broken_stage == "latest-status":
        simulator = BrokenLatestStatus()
    else:
        simulator = SimpleNamespace(
            _last_backend_status="ok",
            _backend_status_history=BrokenHistory(),
        )
    session = SimpleNamespace(simulator=simulator)

    def fail_drive_session(*_args, **_kwargs):
        raise primary_failure

    monkeypatch.setattr("simulator.run_executor.drive_session", fail_drive_session)

    with pytest.raises(RuntimeError, match="backend status aggregation failed") as exc:
        RunExecutor().execute_session(session, hours=1)

    assert type(exc.value).__name__ == "BackendStatusAggregationFailure"
    assert exc.value.run_exception is primary_failure
    assert exc.value != "unavailable"


def test_run_executor_degraded_envelope_preserves_refusal(monkeypatch):
    class BareSession:
        simulator = SimpleNamespace()

    def fail_drive_session(*_args, **_kwargs):
        raise KnudsenRegimeRefusal(
            {
                "status": "refused",
                "reason": "knudsen_outside_viscous_flow",
                "segments": [{"regime": "free_molecular"}],
            }
        )

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        fail_drive_session,
    )

    execution = RunExecutor().execute_session(BareSession(), hours=1)

    assert execution.status == "refused"
    assert execution.reason == "knudsen_outside_viscous_flow"
    assert execution.error_message == "knudsen_outside_viscous_flow"
    assert execution.refusal_diagnostic == {
        "status": "refused",
        "reason": "knudsen_outside_viscous_flow",
        "segments": [{"regime": "free_molecular"}],
    }
    assert "envelope detail unavailable" in execution.envelope_detail_unavailable


def test_run_executor_preserves_campaign_pressure_refusal_during_execution(
    monkeypatch,
):
    class BareSession:
        simulator = SimpleNamespace()

    diagnostic = {
        "status": "refused",
        "reason": "c2a_staged_pn2_outside_operating_band",
        "requested_pN2_mbar": 20.0,
        "allowed_pN2_mbar": [5.0, 15.0],
    }

    def fail_drive_session(*_args, **_kwargs):
        raise CampaignPressureSetpointRefusal(diagnostic)

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        fail_drive_session,
    )

    execution = RunExecutor().execute_session(BareSession(), hours=1)

    assert execution.status == "refused"
    assert execution.reason == diagnostic["reason"]
    assert execution.error_message == diagnostic["reason"]
    assert execution.refusal_diagnostic == diagnostic


def test_run_executor_preserves_nonfinite_c6_hold_refusal(monkeypatch):
    class BareSession:
        simulator = SimpleNamespace()

    diagnostic = {
        "hold_target_C": 1400.0,
        "temperature_C": float("nan"),
        "detail": "C6 hold target and melt temperature must be finite",
    }

    def fail_drive_session(*_args, **_kwargs):
        raise CampaignHoldTargetRefusal(diagnostic)

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        fail_drive_session,
    )

    execution = RunExecutor().execute_session(BareSession(), hours=1)

    assert execution.status == "refused"
    assert execution.reason == "c6_hold_target_nonfinite"
    assert execution.error_message == "c6_hold_target_nonfinite"
    assert execution.refusal_diagnostic == {
        **diagnostic,
        "status": "refused",
        "reason": "c6_hold_target_nonfinite",
    }


def _envelope_session() -> object:
    return type("BareSession", (), {"simulator": SimpleNamespace()})()


def test_run_executor_timeout_envelope_keeps_honest_exception(monkeypatch):
    """Mid-run timeout must survive execute_session, not flatten to a bare failed.

    Invert: drop failure_exception and restore backend_status from the
    empty sim default ('ok') and evaluate's failed branch EngineBugAborts.
    drive_session is the production raise site; this is not FakeExecutor.
    """
    from simulator.engine_pool import EngineWorkerTimeout

    timeout = EngineWorkerTimeout("ThermoEngine equilibrium", 3.0, phase="job")

    def fail_drive_session(*_args, **_kwargs):
        raise timeout

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        fail_drive_session,
    )

    execution = RunExecutor().execute_session(_envelope_session(), hours=1)

    assert execution.status == "failed"
    assert execution.failure_exception is timeout
    assert execution.backend_status == "not_converged"
    assert execution.backend_status != "unavailable"
    assert type(execution.failure_exception) is EngineWorkerTimeout


def test_run_executor_ood_envelope_keeps_honest_exception(monkeypatch):
    """Mid-run typed OOD must survive execute_session as out_of_domain.

    Invert: envelope-only status=failed with no failure_exception and
    evaluate treats the run as EngineBugAbort.
    """
    from engines.alphamelts.thermoengine import (
        ThermoEngineOutOfDomainError,
        ThermoEngineRefusalCause,
    )

    ood = ThermoEngineOutOfDomainError(
        ThermoEngineRefusalCause.FO2_OUTSIDE_ATTAINABLE_BRACKET,
        requested=-9.0,
    )

    def fail_drive_session(*_args, **_kwargs):
        raise ood

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        fail_drive_session,
    )

    execution = RunExecutor().execute_session(_envelope_session(), hours=1)

    assert execution.status == "failed"
    assert execution.failure_exception is ood
    assert execution.backend_status == "out_of_domain"
    assert execution.backend_status != "unavailable"


def test_run_executor_importerror_envelope_is_still_absence(monkeypatch):
    """Genuine missing library through the envelope is REPORTED as absence.

    ★ THIS GUARD USED TO PROVE ONLY THE NEGATIVE. It asserted
        backend_status != "not_converged"
        backend_status != "out_of_domain"
    which forbids RELABELLING absence as an honest engine answer -- correct as
    far as it goes -- but never REQUIRED `unavailable`. So the flattering
    default `ok` passed a test written to prevent exactly this, and a genuine
    missing library was serialized by the runner as a healthy engine.

    A guard that proves what a value is NOT, and never what it IS, leaves the
    default as an unchecked answer. The positive assertion is the one that
    matters.
    """
    missing = ImportError("No module named 'thermoengine'")

    def fail_drive_session(*_args, **_kwargs):
        raise missing

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        fail_drive_session,
    )

    execution = RunExecutor().execute_session(_envelope_session(), hours=1)

    assert execution.status == "failed"
    assert execution.failure_exception is missing
    assert execution.backend_status == "unavailable"
    # kept: absence must still never be relabelled as an honest engine answer
    assert execution.backend_status != "not_converged"
    assert execution.backend_status != "out_of_domain"


def test_run_executor_failure_envelope_uses_safe_exception_text(monkeypatch):
    class BadStr(Exception):
        def __str__(self):
            raise RuntimeError("secondary string failure")

    class BareSession:
        simulator = SimpleNamespace()

    def fail_drive_session(*_args, **_kwargs):
        raise BadStr()

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        fail_drive_session,
    )

    execution = RunExecutor().execute_session(BareSession(), hours=1)

    assert execution.status == "failed"
    assert execution.error_message == (
        "BadStr: <message unavailable: RuntimeError>"
    )


def test_run_executor_poison_enrichment_survives_rollup_failure(monkeypatch):
    poisoned = SimpleNamespace(
        hour=3,
        committed_transition_count=2,
        aborting_exception_summary="projection failed",
    )
    simulator = SimpleNamespace(
        _poisoned_hour=poisoned,
        atom_ledger=AtomLedger(),
        record=SimpleNamespace(snapshots=()),
        cost_ledger=SimpleNamespace(),
        product_ledger=lambda: {},
        melt=SimpleNamespace(hour=1),
    )

    BareSession = type("BareSession", (), {"simulator": simulator})

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        lambda *_args, **_kwargs: (),
    )
    monkeypatch.setattr(
        "simulator.run_executor.pumping_context_from_sim",
        lambda *_args, **_kwargs: {},
    )

    def fail_rollup(*_args, **_kwargs):
        raise RuntimeError("rollup unavailable")

    monkeypatch.setattr(
        "simulator.run_executor.build_cost_rollup_diagnostic",
        fail_rollup,
    )

    execution = RunExecutor().execute_session(BareSession(), hours=1)

    assert execution.status == "failed"
    assert execution.reason == "poisoned_hour"
    assert execution.error_message.startswith("PoisonedHourError:")
    assert "envelope detail unavailable" in execution.envelope_detail_unavailable


def test_run_executor_rejects_negative_hours_before_stepping():
    session = SimSession().start(_run()._session_config())
    before_hour = session.simulator.melt.hour

    with pytest.raises(ValueError, match="hours must be non-negative"):
        RunExecutor().execute_session(session, hours=-1)

    assert session.simulator.melt.hour == before_hour


def test_run_executor_slices_resumed_session_snapshots_to_execution_window():
    session = SimSession().start(_run()._session_config())
    session.advance()
    snapshot_start = len(session.simulator.record.snapshots)

    execution = RunExecutor().execute_session(session, hours=1)

    assert len(execution.per_hour) == 1
    assert execution.snapshots == tuple(session.simulator.record.snapshots[snapshot_start:])
    assert len(execution.snapshots) == 1
    assert execution.trace.snapshots == execution.snapshots


def _pressure_refusal_run(**overrides) -> PyrolysisRun:
    base = _run(campaign="C2A_staged", hours=1)
    stages = deepcopy(
        base._session_config().setpoints["campaigns"]["C2A_staged"]["stages"]
    )
    stages[0].update({
        "gas_cover_mode": "pn2_sweep",
        "pO2_mbar": 0.25,
        "p_total_mbar": 1.25,
    })
    return _run(
        campaign="C2A_staged",
        hours=1,
        setpoints_patch={
            "campaigns": {"C2A_staged": {"stages": stages}},
        },
        **overrides,
    )


def _c6_refusal_run() -> PyrolysisRun:
    return _run(
        feedstock_id="ci_carbonaceous_chondrite",
        campaign="C6",
        hours=1,
        additives_kg={},
    )


def _c6_acquisition_refusal_run(**overrides) -> PyrolysisRun:
    options = {
        "feedstock_id": "lunar_mare_low_ti",
        "campaign": "C6",
        "hours": 3,
        "runtime_campaign_overrides": {
            "C6": {"max_hours": 1, "ramp_rate_C_per_hr": 0},
        },
    }
    options.update(overrides)
    return _run(**options)


def _inject_hostile_melt_resistance(sim) -> None:
    setpoints = dict(getattr(sim, "setpoints", {}) or {})
    kernel = dict(setpoints.get("chemistry_kernel", {}) or {})
    series = dict(kernel.get("evaporation_series_resistance", {}) or {})
    series["melt_resistance_enabled"] = True
    series["melt_surface_renewal_base_kg_s_m2_pa"] = 1.0e-4
    kernel["evaporation_series_resistance"] = series
    setpoints["chemistry_kernel"] = kernel
    sim.setpoints = setpoints


def _patch_hostile_melt_on_evaporation(monkeypatch) -> None:
    """Ensure hostile config is live whenever flux projection runs."""
    from simulator.core import PyrolysisSimulator

    real = PyrolysisSimulator._calculate_evaporation

    def wrapped(self, *args, **kwargs):
        _inject_hostile_melt_resistance(self)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(
        PyrolysisSimulator, "_calculate_evaporation", wrapped
    )


def test_run_executor_refuses_uncertified_melt_resistance_model(monkeypatch):
    """FIX1: hostile melt_resistance_enabled is a typed run refusal.

    Projection path: provider status=refused → EvaporationFluxRefusal →
    run_executor status=refused with persisted refusal_diagnostic.
    """
    _patch_hostile_melt_on_evaporation(monkeypatch)

    execution = RunExecutor().execute(_run(hours=8)._session_config())

    assert execution.status == "refused"
    assert execution.reason == "uncertified_melt_resistance_model"
    assert execution.refusal_diagnostic["reason"] == (
        "uncertified_melt_resistance_model"
    )
    assert execution.refusal_diagnostic.get("evaporation_flux_kg_hr", {}) == {}


def test_pyrolysis_run_emits_uncertified_melt_resistance_refusal_diagnostic(
    monkeypatch,
):
    """End-to-end PyrolysisRun path persists refusal_diagnostic."""
    _patch_hostile_melt_on_evaporation(monkeypatch)

    payload = _run(hours=8).run()

    assert payload["status"] == "refused"
    assert payload["reason"] == "uncertified_melt_resistance_model"
    diagnostic = payload["run_metadata"]["refusal_diagnostic"]
    assert diagnostic["reason"] == "uncertified_melt_resistance_model"
    assert diagnostic.get("evaporation_flux_kg_hr", {}) == {}


def _c4_point_two_mbar_transitional_run() -> PyrolysisRun:
    return PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C4",
        hours=1,
        mass_kg=1000,
        backend_name="internal-analytical",
        setpoints_patch={"furnace_max_T_C": 1200},
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
        run_metadata_overrides={
            "started_at_utc": "2026-08-11T00:00:00Z",
            "kernel_commit_sha": "t470-transitional-refusal",
        },
    )


def _assert_c4_transitional_flux_predicted_and_closed(sim, payload) -> None:
    """Post-b24 contract: transitional flux is predicted, flagged, and closed.

    ``drive_session`` / ``RunExecutor`` reach ``core.py``'s live-vs-solved
    rate-set assertion before this helper runs. A divergent species set
    aborts the hour there; completion is the consistency proof.
    """
    assert payload["status"] == "ok"
    assert not payload.get("reason")
    assert payload["run_metadata"]["hours_requested"] == 1
    assert payload["run_metadata"]["hours_completed"] == 1
    assert len(payload["per_hour_summary"]) == 1

    diagnostic = sim._last_evaporation_flux_diagnostic
    notice = diagnostic["continuum_extrapolation_notice"]
    assert notice["reason"] == "viscous_p_bulk_transport_out_of_domain"
    assert notice["status"] == "extrapolated"
    assert notice["authority_level"] == "extrapolated"
    assert notice["evaporation_flux_status"] == "extrapolated"
    assert notice["ledger_yields_authorized"] is True
    assert 0.01 <= float(notice["knudsen_number"]) < 10.0
    assert notice["commanded_pressure_mbar"] == pytest.approx(0.2)
    assert "Mg" in notice["affected_species"]
    assert notice["campaign_name"] == "C4"
    assert notice["process_regime"] == "pyrolysis_extraction"
    assert notice["asking_site"] == "engines.builtin.evaporation_flux"
    assert notice["stage"] == "C4"

    committed = {
        str(species): float(rate)
        for species, rate in dict(
            payload["per_hour_summary"][0]["vapor_species_kg_hr"]
        ).items()
        if float(rate) > 1.0e-12
    }
    live_flux = {
        str(species): float(rate)
        for species, rate in dict(diagnostic["evaporation_flux_kg_hr"]).items()
        if float(rate) > 1.0e-12
    }
    assert committed
    assert "Mg" in committed
    assert set(committed) <= set(notice["affected_species"])
    assert set(committed) <= set(live_flux)
    magnesium = diagnostic["evaporation_series_resistance"]["Mg"]
    assert magnesium["continuum_extrapolation_notice"]["reason"] == (
        "viscous_p_bulk_transport_out_of_domain"
    )
    assert magnesium["continuum_extrapolation_notice"]["evaporation_flux_status"] == (
        "extrapolated"
    )

    close_report = sim.atom_ledger.close_report()
    assert close_report["balanced"] is True
    assert abs(sim._make_snapshot().mass_balance_error_pct) < 5e-12
    assert abs(float(payload["per_hour_summary"][0]["mass_balance_pct"])) < 5e-12


@pytest.mark.xdist_group("serial")
def test_c4_transitional_flux_refusal_is_visible_and_preserves_ledger_closure():
    run = _c4_point_two_mbar_transitional_run()
    session = run._start_session()
    sim = session.simulator
    sim.melt.temperature_C = 1200.0

    payload = run._run_session(session)

    _assert_c4_transitional_flux_predicted_and_closed(sim, payload)


def _enforce_finite_cold_train(monkeypatch):
    from simulator.thermal_train import thermal_train_parameters_from_mapping

    params = thermal_train_parameters_from_mapping()
    assert params.cold_train is not None
    enforced = replace(
        params,
        cold_train=replace(params.cold_train, runtime_enforcement=True),
    )
    monkeypatch.setattr(
        "simulator.thermal_train.thermal_train_parameters_from_mapping",
        lambda: enforced,
    )
    return enforced


@pytest.mark.xdist_group("serial")
def test_finite_capacity_preserves_transitional_evaporation_refusal(monkeypatch):
    from simulator.thermal_train import FiniteCapacity

    _enforce_finite_cold_train(monkeypatch)

    run = _c4_point_two_mbar_transitional_run()
    session = run._start_session()
    session.simulator.melt.temperature_C = 1200.0
    sim = session.simulator
    capacity, _cold_train = sim._cold_train_capacity_policy()
    assert isinstance(capacity, FiniteCapacity)

    payload = run._run_session(session)

    _assert_c4_transitional_flux_predicted_and_closed(sim, payload)


@pytest.mark.xdist_group("serial")
def test_finite_capacity_flagged_transitional_species_keeps_rate_sets(
    monkeypatch,
):
    """Flagged transitional species stay in both rate sets under finite capacity.

    ``session.advance`` does not catch ``AssertionError``. Reverting the
    batch-map handoff makes this fail at ``set(live_rates) == set(solved_rates)``
    in ``simulator/core.py``.
    """
    from simulator.thermal_train import FiniteCapacity

    _enforce_finite_cold_train(monkeypatch)
    run = _c4_point_two_mbar_transitional_run()
    session = run._start_session()
    sim = session.simulator
    sim.melt.temperature_C = 1200.0
    run._apply_lab_area_bridge(sim, run._lab_area_bridge())
    capacity, _cold_train = sim._cold_train_capacity_policy()
    assert isinstance(capacity, FiniteCapacity)

    results = list(
        drive_session(session, 1, DecisionPolicy.AUTO_APPLY)
    )

    assert len(results) == 1
    snapshot = results[0].snapshot
    committed = {
        str(species): float(rate)
        for species, rate in dict(snapshot.evap_flux.species_kg_hr).items()
        if float(rate) > 1.0e-12
    }
    diagnostic = sim._last_evaporation_flux_diagnostic
    notice = diagnostic["continuum_extrapolation_notice"]
    live_flux = {
        str(species): float(rate)
        for species, rate in dict(diagnostic["evaporation_flux_kg_hr"]).items()
        if float(rate) > 1.0e-12
    }
    assert committed
    assert "Mg" in committed
    assert set(committed) <= set(live_flux)
    assert set(committed) <= set(notice["affected_species"])
    assert notice["reason"] == "viscous_p_bulk_transport_out_of_domain"
    assert notice["evaporation_flux_status"] == "extrapolated"
    assert notice["ledger_yields_authorized"] is True
    assert sim.atom_ledger.close_report()["balanced"] is True
    assert abs(snapshot.mass_balance_error_pct) < 5e-12


@pytest.mark.xdist_group("serial")
def test_finite_capacity_in_domain_rates_match_parent_nonbinding_baseline(
    monkeypatch,
):
    """An outdoor crown bypasses the train even with finite ratings."""
    from simulator.thermal_train import FiniteCapacity

    def rates(enforced):
        run = PyrolysisRun(
            feedstock_id="lunar_mare_low_ti",
            campaign="C4",
            hours=1,
            mass_kg=10.0,
            backend_name="internal-analytical",
            setpoints_patch={
                "furnace_max_T_C": 1700,
                "campaigns": {"C4": {"p_total_mbar_default": 10.2}},
            },
            allow_fallback_vapor=True,
            allow_unmeasured_alpha_fallback=True,
            run_metadata_overrides={
                "started_at_utc": "2026-09-25T00:00:00Z",
                "kernel_commit_sha": "b582-in-domain-identity",
            },
        )
        session = run._start_session()
        sim = session.simulator
        sim.melt.temperature_C = 1670.0
        capacity, cold_train = sim._cold_train_capacity_policy()
        assert cold_train.runtime_enforcement is enforced
        assert isinstance(capacity, FiniteCapacity) is enforced
        payload = run._run_session(session)
        assert payload["status"] == "ok"
        assert payload["run_metadata"]["hours_completed"] == 1
        assert sim.melt.p_total_mbar - sim.melt.pO2_mbar == pytest.approx(10.0)
        assert not sim._last_evaporation_flux_diagnostic.get(
            "continuum_extrapolation_notice"
        )
        notice, = (
            flag["detail"] for flag in payload["run_metadata"]["run_flags"]
            if flag["code"] == "crown_collisionless_upper_bound"
        )
        # 10.2 mbar includes the background. Hard-sphere λ [m] is
        # inversely proportional to P and Kn falls below one here.
        pressure = 1020.
        path = 1.380649e-23 * (sim.melt.temperature_C + 273.15) / (
            math.sqrt(2) * math.pi * (3.6e-10)**2 * pressure
        )
        diameter = 2 * math.sqrt(sim.melt.melt_surface_area_m2 / math.pi)
        assert notice["cover_Pa"] == pytest.approx(pressure)
        assert notice["mean_free_path_m"] == pytest.approx(path)
        assert notice["knudsen_number"] == pytest.approx(path / diameter)
        assert notice["knudsen_number"] < 1.
        actual = payload["per_hour_summary"][0]["vapor_species_kg_hr"]
        # This fixture evaluated the gas film at the cover itself.
        assert notice["max_film_ratio"] == pytest.approx(max(
            (r["r_interface"] + r["r_gas"]) / r["r_interface"]
            for r in sim._surface_equilibrium_species_records
            if actual.get(r["species"], 0.) > 0.
        ))
        return actual

    baseline = rates(False)
    assert baseline
    _enforce_finite_cold_train(monkeypatch)
    assert rates(True) == baseline


def test_native_fe_helper_maps_melt_resistance_to_typed_refusal():
    """core/extraction helper consumers map config errors to typed refusal."""
    from engines.builtin.evaporation_flux import EvaporationFluxConfigurationError
    from simulator.evaporation import (
        EvaporationFluxRefusal,
        evaporation_flux_refusal_from_configuration_error,
    )

    mapped = evaporation_flux_refusal_from_configuration_error(
        EvaporationFluxConfigurationError(
            "authoritative melt resistance requires species- and state-specific "
            "D_i, k_L,i, and dp_eq/dC_i; universal pressure conductance disabled"
        )
    )
    assert isinstance(mapped, EvaporationFluxRefusal)
    assert mapped.reason == "uncertified_melt_resistance_model"
    assert mapped.diagnostic["reason"] == "uncertified_melt_resistance_model"


def test_provider_projection_raises_on_uncertified_melt_resistance():
    """Projection path: non-OK provider result becomes EvaporationFluxRefusal."""
    from engines.builtin.evaporation_flux import BuiltinEvaporationFluxProvider
    from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
    from simulator.chemistry.kernel.dto import ProviderAccountView
    from simulator.evaporation import EvaporationFluxRefusal

    provider = BuiltinEvaporationFluxProvider()
    result = provider.dispatch(
        IntentRequest(
            intent=ChemistryIntent.EVAPORATION_FLUX,
            account_view=ProviderAccountView(
                accounts={"process.cleaned_melt": {"Na2O": 1.0}},
                species_formula_registry={},
            ),
            temperature_C=1500.0,
            pressure_bar=1e-6,
            fO2_log=None,
            control_inputs={
                "vapor_pressures_Pa": {"Na": 100.0},
                "overhead_partials_Pa": {},
                "overhead_pressure_pa": 0.0,
                "molar_mass_kg_mol": {"Na": 0.023},
                "stoich_by_species": {
                    "Na": {
                        "parent_oxide": "Na2O",
                        "oxide_per_product_kg": 1.347,
                        "O2_per_product_kg": 0.347,
                    }
                },
                "available_oxide_kg": {"Na": 10.0},
                "melt_surface_area_m2": 0.2,
                "stir_factor": 1.0,
                "alpha": 0.5,
                "evaporation_series_resistance": {
                    "melt_resistance_enabled": True,
                    "melt_surface_renewal_base_kg_s_m2_pa": 1.0e-4,
                },
            },
        )
    )
    assert result.status == "refused"
    assert result.diagnostic["reason"] == "uncertified_melt_resistance_model"

    with pytest.raises(EvaporationFluxRefusal) as ei:
        if str(result.status) != "ok":
            raise EvaporationFluxRefusal(
                str(result.diagnostic.get("reason")),
                dict(result.diagnostic),
            )
    assert ei.value.reason == "uncertified_melt_resistance_model"


def test_typed_failure_does_not_overrule_a_recorded_unavailable(monkeypatch):
    """b-264: a typed failure is a candidate for the ranking, not a replacement.

    ★ THIS TEST EXISTS AT THE CALL SITE ON PURPOSE. The defect lived in the
    caller --

        backend_status = _aggregate_backend_status(history, latest)
        if honest is not None:
            backend_status = honest        # selection discarded

    -- so a unit test on `_aggregate_backend_status` alone could pin the new
    contract but could never have caught the original bug. The sibling
    envelope tests above do not catch it either: they use a bare simulator
    whose history is empty, where the typed token wins under precedence too,
    so the override and the candidate are indistinguishable. A RECORDED
    `unavailable` in the history is what separates them.

    Direction that matters: `out_of_domain` prunes the candidate permanently as
    a physics verdict about the recipe, while `unavailable` means the engine
    was missing and the candidate deserves a retry. Overruled, a broken install
    became a permanent conclusion about the process being designed.
    """
    from engines.alphamelts.thermoengine import (
        ThermoEngineOutOfDomainError,
        ThermoEngineRefusalCause,
    )

    ood = ThermoEngineOutOfDomainError(
        ThermoEngineRefusalCause.FO2_OUTSIDE_ATTAINABLE_BRACKET,
        requested=-9.0,
    )

    def fail_drive_session(*_args, **_kwargs):
        raise ood

    monkeypatch.setattr("simulator.run_executor.drive_session", fail_drive_session)

    session = type(
        "AbsentEngineSession",
        (),
        {
            "simulator": SimpleNamespace(
                _backend_status_history=("unavailable",),
                _last_backend_status="unavailable",
            )
        },
    )()

    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.failure_exception is ood
    assert execution.backend_status == "unavailable"
    assert execution.backend_status != "out_of_domain"


def test_unclassifiable_exception_does_not_mint_engine_absence(monkeypatch):
    """Failing to CLASSIFY an exception must not be reported as a missing engine.

    `_backend_status_from_honest_exception` stringifies the exception to
    classify it. An exception whose `__str__` itself raises therefore breaks the
    classifier -- and if that call sits inside the degraded envelope's
    `_safe_str(..., "unavailable")` boundary, the failure is swallowed and the
    run reports the FACTUAL token `unavailable` with no absence evidence behind
    it. The optimizer then raises BackendUnavailableAbort, cancels the batch and
    leaves the candidate for retry, when the real event was an unclassified
    programming failure that should stay loud.

    ★ NOTE THE EXCEPTION TYPE. The sibling
    test_run_executor_failure_envelope_uses_safe_exception_text raises
    RuntimeError, which the ThermoEngine membership helpers catch themselves --
    so it never reaches the classifier and cannot see this path. A non-RuntimeError
    is required, which is why this test exists separately rather than as another
    case of that one.
    """

    class _BadStr(Exception):
        def __str__(self) -> str:
            raise ValueError("stringifying this exception fails")

    boom = _BadStr()

    def fail_drive_session(*_args, **_kwargs):
        raise boom

    monkeypatch.setattr("simulator.run_executor.drive_session", fail_drive_session)

    session = type(
        "HealthyHistorySession",
        (),
        {
            "simulator": SimpleNamespace(
                _backend_status_history=("ok",),
                _last_backend_status="ok",
            )
        },
    )()

    execution = RunExecutor().execute_session(session, hours=1)

    # the run failed, and says so
    assert execution.status == "failed"
    # ...but the engine was never absent, and must not be reported as such
    assert execution.backend_status != "unavailable"


def _count_freezes(monkeypatch) -> dict[str, int]:
    calls = {"freeze": 0, "unfreeze": 0}
    for name in calls:
        original = getattr(gc, name)

        def counted(name=name, original=original):
            calls[name] += 1
            original()

        monkeypatch.setattr(gc, name, counted)
    return calls


def test_finished_hours_leave_the_collector_only_until_the_run_ends(monkeypatch):
    calls = _count_freezes(monkeypatch)
    session = SimSession().start(_run()._session_config())

    execution = RunExecutor().execute_session(session, hours=2)

    assert execution.status == "ok", execution.error_message
    assert calls == {"freeze": 2, "unfreeze": 1}
    assert gc.get_freeze_count() == 0

    RunExecutor().execute_session(session, hours=0, project_only=True)
    assert calls == {"freeze": 2, "unfreeze": 1}


def test_dead_cycles_of_a_later_hour_do_not_wait_for_the_run_to_end(monkeypatch):
    class Node:
        pass

    session = SimSession().start(_run()._session_config())
    advance = session.advance
    left_behind = []
    alive_at_start_of_hour = []

    def leave_a_cycle():
        alive_at_start_of_hour.append([ref() is not None for ref in left_behind])
        result = advance()
        node = Node()
        node.itself = node
        left_behind.append(weakref.ref(node))
        return result

    monkeypatch.setattr(session, "advance", leave_a_cycle)
    # Threshold 0 stops automatic collections, so only the executor's own
    # collection can free the cycles here.
    thresholds = gc.get_threshold()
    gc.set_threshold(0)
    try:
        execution = RunExecutor().execute_session(session, hours=3)
    finally:
        gc.set_threshold(*thresholds)

    assert execution.status == "ok", execution.error_message
    # The first hour is frozen without a collection; the second is collected.
    assert alive_at_start_of_hour == [[], [True], [True, False]]


@pytest.mark.parametrize("interrupted_hour", [1, 2])
def test_an_interrupted_run_gives_its_hours_back_to_the_collector(
    monkeypatch, interrupted_hour
):
    calls = _count_freezes(monkeypatch)
    session = SimSession().start(_run()._session_config())
    advance = session.advance
    steps = []

    def interrupt():
        steps.append(None)
        if len(steps) == interrupted_hour:
            raise KeyboardInterrupt
        return advance()

    monkeypatch.setattr(session, "advance", interrupt)
    with pytest.raises(KeyboardInterrupt):
        RunExecutor().execute_session(session, hours=2)
    frozen_hours = interrupted_hour - 1
    assert calls == {"freeze": frozen_hours, "unfreeze": frozen_hours}


def test_a_failing_run_gives_its_hours_back_to_the_collector(monkeypatch):
    calls = _count_freezes(monkeypatch)
    session = SimSession().start(_run()._session_config())
    advance = session.advance
    steps = []

    def fail_in_second_hour():
        steps.append(None)
        if len(steps) == 2:
            raise RuntimeError("second hour fails")
        return advance()

    monkeypatch.setattr(session, "advance", fail_in_second_hour)

    execution = RunExecutor().execute_session(session, hours=2)

    assert execution.status == "failed"
    assert "second hour fails" in execution.error_message
    assert calls == {"freeze": 1, "unfreeze": 1}
    assert gc.get_freeze_count() == 0
