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


class _GateEngineWatchdogTimeout(TimeoutError):
    """A gate engine call hit its wall-clock hang watchdog."""

    def __init__(
        self,
        engine: str,
        cpu_seconds: float,
        *,
        cpu_sample_not_measurement: bool = False,
    ) -> None:
        self.engine = str(engine)
        self.cpu_seconds_consumed = max(0.0, float(cpu_seconds))
        self.cpu_sample_not_measurement = bool(cpu_sample_not_measurement)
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
        cpu_seconds_consumed: float,
        reason: str = 'gate_engine_watchdog_exhausted',
        cpu_sample_not_measurement: bool = False,
    ) -> None:
        self.engine = str(engine)
        self.reason = str(reason)
        self.attempt_count = int(attempt_count)
        self.cpu_seconds_consumed = max(0.0, float(cpu_seconds_consumed))
        self.cpu_sample_not_measurement = bool(cpu_sample_not_measurement)
        self.diagnostics = {
            'reason': self.reason,
            'engine': self.engine,
            'disposition': self.disposition,
            'backend_failure_disposition': self.failure_disposition,
            'attempt_count': self.attempt_count,
        }
        super().__init__(
            f'{self.engine} gate engine stopped: {self.reason}; '
            f'attempts={self.attempt_count}; '
            f'cpu_seconds_consumed={self.cpu_seconds_consumed:.3f}'
            + (
                ' (abort-time process sample; not a measurement)'
                if self.cpu_sample_not_measurement
                else ''
            )
        )


def process_tree_cpu_seconds(pid: int) -> float:
    """Return user+system CPU time for a process and its live descendants.

    ``psutil`` is already a project dependency. Process CPU time includes the
    sum across its threads; adding descendants covers the MAGEMin warm
    worker's CLI subprocess while it is still running.
    """
    import psutil

    try:
        root = psutil.Process(int(pid))
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return 0.0

    total = 0.0
    processes: list[Any] = [root]
    try:
        processes.extend(root.children(recursive=True))
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    for process in processes:
        try:
            times = process.cpu_times()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        total += float(times.user) + float(times.system)
    return total


def run_gate_engine_with_watchdog_retries(engine: str, call):
    """Retry one unchanged gate call after watchdog-only expiries.

    The callable must create a fresh worker for each invocation. A CPU-budget
    overrun is a resource refusal, never a physics result, and is not retried.
    Exhausting the wall watchdog is also an environment refusal and stops the
    run after the configured fresh-worker attempts.
    """
    consumed = 0.0
    cpu_sample_not_measurement = False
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
        except _GateEngineWatchdogTimeout as exc:
            consumed += exc.cpu_seconds_consumed
            cpu_sample_not_measurement = (
                cpu_sample_not_measurement or exc.cpu_sample_not_measurement
            )
            if attempt == GATE_ENGINE_WATCHDOG_ATTEMPTS:
                raise _GateEngineEnvironmentRefusal(
                    engine,
                    attempt_count=attempt,
                    cpu_seconds_consumed=consumed,
                    cpu_sample_not_measurement=cpu_sample_not_measurement,
                ) from exc
    raise AssertionError('watchdog retry loop exited without a result')
