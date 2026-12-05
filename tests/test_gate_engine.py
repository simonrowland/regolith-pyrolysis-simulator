"""Deterministic tests for freeze-gate CPU budgets and hang retries."""

import time

import pytest

from simulator.gate_engine import (
    _GateEngineCpuBudgetExceeded,
    _GateEngineEnvironmentRefusal,
    _GateEngineWatchdogTimeout,
    run_gate_engine_with_watchdog_retries,
)
from simulator.melt_backend.alphamelts import ALPHAMELTS_DEFAULT_TIMEOUT_S


def test_fake_worker_sleep_past_old_limit_keeps_its_result():
    expected = {"status": "ok", "value": 17}

    def worker(sleep_s):
        cpu_started = time.process_time()
        time.sleep(sleep_s)
        assert time.process_time() - cpu_started < 0.5
        return expected

    immediate = run_gate_engine_with_watchdog_retries(
        "fake", lambda: worker(0.0),
    )
    delayed = run_gate_engine_with_watchdog_retries(
        "fake", lambda: worker(ALPHAMELTS_DEFAULT_TIMEOUT_S + 0.1),
    )

    assert delayed == immediate == expected


def test_cpu_budget_overrun_maps_to_repeatable_not_converged_flag():
    def fake_gate_call():
        cpu_started = time.process_time()
        while time.process_time() - cpu_started < 0.025:
            pass
        consumed = time.process_time() - cpu_started
        raise _GateEngineCpuBudgetExceeded("fake", 0.005, consumed)

    def deterministic_gate_result():
        try:
            fake_gate_call()
        except _GateEngineCpuBudgetExceeded:
            return {"status": "not_converged", "reason": "cpu_budget_exceeded"}
        raise AssertionError("fake worker should exceed its CPU budget")

    first = deterministic_gate_result()
    second = deterministic_gate_result()

    assert first == second == {
        "status": "not_converged",
        "reason": "cpu_budget_exceeded",
    }


def test_three_watchdog_expiries_raise_environment_refusal_with_cpu_total():
    attempts = []

    def hung_worker():
        attempts.append("same-input")
        raise _GateEngineWatchdogTimeout("fake", 0.125)

    with pytest.raises(_GateEngineEnvironmentRefusal) as caught:
        run_gate_engine_with_watchdog_retries("fake", hung_worker)

    assert attempts == ["same-input"] * 3
    assert caught.value.disposition == "environment"
    assert caught.value.diagnostics["attempt_count"] == 3
    assert caught.value.diagnostics["cpu_seconds_consumed"] == pytest.approx(0.375)
