"""CPU budgets and hang-watchdog outcomes for freeze-gate engines."""

from __future__ import annotations

from typing import Any

GATE_ENGINE_WATCHDOG_ATTEMPTS = 3


class _GateEngineCpuBudgetExceeded(RuntimeError):
    """A gate engine spent more CPU on one call than its input budget."""

    def __init__(self, engine: str, budget_s: float, cpu_seconds: float) -> None:
        self.engine = str(engine)
        self.budget_s = float(budget_s)
        self.cpu_seconds_consumed = max(0.0, float(cpu_seconds))
        super().__init__(
            f'{self.engine} gate engine exceeded its CPU resource guard'
        )


class _GateEngineCpuMeasurementUnavailable(RuntimeError):
    """A gate call cannot make its CPU resource decision without a sample."""

    def __init__(self, engine: str) -> None:
        self.engine = str(engine)
        super().__init__(f'{self.engine} gate engine CPU measurement unavailable')


class _GateEngineWatchdogTimeout(TimeoutError):
    """A gate engine call hit its wall-clock hang watchdog."""

    def __init__(
        self,
        engine: str,
        cpu_seconds: float | None,
        *,
        call_wall_seconds: float | None = None,
        call_cpu_seconds: float | None = None,
    ) -> None:
        self.engine = str(engine)
        self.cpu_seconds_consumed = (
            None if cpu_seconds is None else max(0.0, float(cpu_seconds))
        )
        self.call_wall_seconds = (
            None if call_wall_seconds is None
            else max(0.0, float(call_wall_seconds))
        )
        self.call_cpu_seconds = (
            None if call_cpu_seconds is None
            else max(0.0, float(call_cpu_seconds))
        )
        super().__init__(f'{self.engine} gate engine watchdog expired')


class _GateEngineEnvironmentRefusal(RuntimeError):
    """A gate resource or watchdog stop that must not select a curve."""

    disposition = 'environment'
    failure_disposition = 'environment'

    def __init__(
        self,
        engine: str,
        *,
        attempt_count: int,
        cpu_seconds_consumed: float | None,
        reason: str = 'gate_engine_watchdog_exhausted',
        last_call_wall_seconds: float | None = None,
        last_call_cpu_seconds: float | None = None,
    ) -> None:
        self.engine = str(engine)
        self.reason = str(reason)
        self.attempt_count = int(attempt_count)
        self.cpu_seconds_consumed = (
            None
            if cpu_seconds_consumed is None
            else max(0.0, float(cpu_seconds_consumed))
        )
        self.last_call_wall_seconds = (
            None if last_call_wall_seconds is None
            else max(0.0, float(last_call_wall_seconds))
        )
        self.last_call_cpu_seconds = (
            None if last_call_cpu_seconds is None
            else max(0.0, float(last_call_cpu_seconds))
        )
        self.diagnostics = {
            'reason': self.reason,
            'engine': self.engine,
            'disposition': self.disposition,
            'backend_failure_disposition': self.failure_disposition,
            'attempt_count': self.attempt_count,
        }
        super().__init__(
            f'{self.engine} gate engine stopped: {self.reason}; '
            f'attempts={self.attempt_count}'
            + (
                f'; cpu_seconds_consumed={self.cpu_seconds_consumed:.3f}'
                if self.cpu_seconds_consumed is not None
                else ''
            )
            + (
                f'; last_call_wall_seconds={self.last_call_wall_seconds:.3f}'
                if self.last_call_wall_seconds is not None
                else ''
            )
            + (
                f'; last_call_cpu_seconds={self.last_call_cpu_seconds:.3f}'
                if self.last_call_cpu_seconds is not None
                else ''
            )
        )


def process_cpu_seconds(pid: int) -> float | None:
    """Return user+system CPU time for one live engine process."""
    import psutil

    try:
        times = psutil.Process(int(pid)).cpu_times()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None
    return float(times.user) + float(times.system)


def reaped_child_cpu_seconds_since(usage_before: Any) -> float | None:
    """Return child CPU since a snapshot, after the child has been reaped."""
    import resource

    try:
        usage_after = resource.getrusage(resource.RUSAGE_CHILDREN)
        user_before = float(usage_before.ru_utime)
        system_before = float(usage_before.ru_stime)
        user_after = float(usage_after.ru_utime)
        system_after = float(usage_after.ru_stime)
    except (AttributeError, OSError, TypeError, ValueError, OverflowError):
        return None
    return max(0.0, user_after - user_before + system_after - system_before)


def run_gate_engine_with_watchdog_retries(engine: str, call):
    """Retry one unchanged gate call after watchdog-only expiries.

    The callable must create a fresh worker for each invocation. A CPU-budget
    overrun is a resource refusal, never a physics result, and is not retried.
    Exhausting the wall watchdog is also an environment refusal and stops the
    run after the configured fresh-worker attempts.
    """
    consumed = 0.0
    cpu_sample_available = True
    last_call_wall_seconds = None
    last_call_cpu_seconds = None
    for attempt in range(1, GATE_ENGINE_WATCHDOG_ATTEMPTS + 1):
        try:
            return call()
        except _GateEngineCpuBudgetExceeded as exc:
            raise _GateEngineEnvironmentRefusal(
                engine,
                attempt_count=attempt,
                cpu_seconds_consumed=exc.cpu_seconds_consumed,
                reason='gate_engine_cpu_budget_exhausted',
            ) from exc
        except _GateEngineCpuMeasurementUnavailable as exc:
            raise _GateEngineEnvironmentRefusal(
                engine,
                attempt_count=attempt,
                cpu_seconds_consumed=None,
                reason='gate_engine_cpu_measurement_unavailable',
            ) from exc
        except _GateEngineWatchdogTimeout as exc:
            last_call_wall_seconds = exc.call_wall_seconds
            last_call_cpu_seconds = exc.call_cpu_seconds
            if exc.cpu_seconds_consumed is None:
                cpu_sample_available = False
            elif cpu_sample_available:
                consumed += exc.cpu_seconds_consumed
            if attempt == GATE_ENGINE_WATCHDOG_ATTEMPTS:
                raise _GateEngineEnvironmentRefusal(
                    engine,
                    attempt_count=attempt,
                    cpu_seconds_consumed=(consumed if cpu_sample_available else None),
                    last_call_wall_seconds=last_call_wall_seconds,
                    last_call_cpu_seconds=last_call_cpu_seconds,
                ) from exc
    raise AssertionError('watchdog retry loop exited without a result')
