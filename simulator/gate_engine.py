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
            f'{self.engine} gate engine exceeded CPU budget '
            f'{self.budget_s:g}s after {self.cpu_seconds_consumed:.3f}s CPU'
        )


class _GateEngineWatchdogTimeout(TimeoutError):
    """A gate engine call hit its wall-clock hang watchdog."""

    def __init__(self, engine: str, cpu_seconds: float) -> None:
        self.engine = str(engine)
        self.cpu_seconds_consumed = max(0.0, float(cpu_seconds))
        super().__init__(
            f'{self.engine} gate engine watchdog expired after '
            f'{self.cpu_seconds_consumed:.3f}s CPU'
        )


class _GateEngineEnvironmentRefusal(RuntimeError):
    """Three consecutive gate watchdog expiries stop the run as environment."""

    disposition = 'environment'
    failure_disposition = 'environment'

    def __init__(
        self,
        engine: str,
        *,
        attempt_count: int,
        cpu_seconds_consumed: float,
    ) -> None:
        self.engine = str(engine)
        self.attempt_count = int(attempt_count)
        self.cpu_seconds_consumed = max(0.0, float(cpu_seconds_consumed))
        self.diagnostics = {
            'reason': 'gate_engine_watchdog_exhausted',
            'engine': self.engine,
            'disposition': self.disposition,
            'backend_failure_disposition': self.failure_disposition,
            'attempt_count': self.attempt_count,
            'cpu_seconds_consumed': self.cpu_seconds_consumed,
        }
        super().__init__(
            f'{self.engine} gate engine stopped after '
            f'{self.attempt_count} watchdog attempts '
            f'({self.cpu_seconds_consumed:.3f}s CPU consumed)'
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
    overrun is deliberately not caught here: it is a deterministic
    not-converged physics result, while exhausting the wall watchdog is an
    environment refusal and must stop the run.
    """
    consumed = 0.0
    for attempt in range(1, GATE_ENGINE_WATCHDOG_ATTEMPTS + 1):
        try:
            return call()
        except _GateEngineWatchdogTimeout as exc:
            consumed += exc.cpu_seconds_consumed
            if attempt == GATE_ENGINE_WATCHDOG_ATTEMPTS:
                raise _GateEngineEnvironmentRefusal(
                    engine,
                    attempt_count=attempt,
                    cpu_seconds_consumed=consumed,
                ) from exc
    raise AssertionError('watchdog retry loop exited without a result')
