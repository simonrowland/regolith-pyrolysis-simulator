"""Deterministic tests for freeze-gate CPU budgets and hang retries."""

import time

import pytest

from simulator.gate_engine import (
    _GateEngineCpuBudgetExceeded,
    _GateEngineCpuMeasurementUnavailable,
    _GateEngineEnvironmentRefusal,
    _GateEngineWatchdogTimeout,
    process_cpu_seconds,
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
        "fake", lambda: worker(ALPHAMELTS_DEFAULT_TIMEOUT_S * 2 + 0.1),
    )

    assert delayed == immediate == expected


def test_cpu_budget_overrun_bubbles_to_engine_without_retry():
    attempts = []

    def fake_gate_call():
        attempts.append('same-input')
        cpu_started = time.process_time()
        while time.process_time() - cpu_started < 0.025:
            pass
        consumed = time.process_time() - cpu_started
        raise _GateEngineCpuBudgetExceeded(
            "fake", 0.005, consumed, call_kind='gate_step',
        )

    with pytest.raises(_GateEngineCpuBudgetExceeded) as caught:
        run_gate_engine_with_watchdog_retries("fake", fake_gate_call)

    assert attempts == ['same-input']
    assert caught.value.call_kind == 'gate_step'
    assert caught.value.cpu_seconds_consumed > 0.0


def test_cpu_overrun_after_watchdog_retry_bubbles_without_another_retry():
    calls = []

    def call():
        calls.append('same-input')
        if len(calls) == 1:
            raise _GateEngineWatchdogTimeout('fake', 0.25)
        raise _GateEngineCpuBudgetExceeded(
            'fake', 1.0, 1.25, call_kind='gate_step',
        )

    with pytest.raises(_GateEngineCpuBudgetExceeded) as caught:
        run_gate_engine_with_watchdog_retries('fake', call)

    assert calls == ['same-input', 'same-input']
    assert caught.value.cpu_seconds_consumed == pytest.approx(1.25)
    assert caught.value.call_kind == 'gate_step'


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
    assert caught.value.cpu_seconds_consumed == pytest.approx(0.375)
    assert 'cpu_seconds_consumed' not in caught.value.diagnostics
    assert 'cpu_seconds_consumed=0.375' in str(caught.value)


def test_watchdog_refusal_omits_cpu_when_no_sample_exists():
    def hung_worker():
        raise _GateEngineWatchdogTimeout('fake', None)

    with pytest.raises(_GateEngineEnvironmentRefusal) as caught:
        run_gate_engine_with_watchdog_retries('fake', hung_worker)

    assert caught.value.cpu_seconds_consumed is None
    assert 'cpu_seconds_consumed=' not in str(caught.value)


def test_missing_cpu_sample_is_typed_environment_stop_without_retry():
    attempts = []

    def call_without_cpu_sample():
        attempts.append('same-input')
        raise _GateEngineCpuMeasurementUnavailable('fake')

    with pytest.raises(_GateEngineEnvironmentRefusal) as caught:
        run_gate_engine_with_watchdog_retries(
            'fake', call_without_cpu_sample,
        )

    assert attempts == ['same-input']
    assert caught.value.reason == 'gate_engine_cpu_measurement_unavailable'
    assert caught.value.disposition == 'environment'
    assert caught.value.attempt_count == 1
    assert caught.value.cpu_seconds_consumed is None


@pytest.mark.parametrize(
    'exception_name', ('ZombieProcess', 'NoSuchProcess', 'AccessDenied'),
)
def test_exited_process_cpu_read_errors_are_missing_samples(
    monkeypatch, exception_name,
):
    import psutil

    error_type = getattr(psutil, exception_name)

    class Process:
        def cpu_times(self):
            raise error_type(991337)

    monkeypatch.setattr(psutil, 'Process', lambda _pid: Process())

    assert process_cpu_seconds(991337) is None
