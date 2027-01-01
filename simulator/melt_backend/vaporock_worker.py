"""Translate a private VapoRock runner into an EngineWorkerPool slot."""

from multiprocessing import Pipe
import threading
import time

from openvapour.engines import vaporock
from openvapour.runner.failures import (
    MissingProgram, NativeError, RunnerDied, RunnerError, RunnerTimeout,
)
import simulator.engine_pool as engine_pool
from simulator.engine_pool import (
    EngineWorkerDied, EngineWorkerRemoteError, EngineWorkerTimeout,
)


class VapoRockWorker:
    def __init__(self, *, name, reuse_system, startup_timeout_s, call_timeout_s,
                 diagnostic_log_path, project):
        self.name = name
        self.reuse_system = reuse_system
        self.startup_timeout_s = startup_timeout_s
        self.call_timeout_s = call_timeout_s
        self.diagnostic_log_path = diagnostic_log_path
        self.project = project
        self.runner = self.abort = None
        self.disabled = self.launching = False
        self.reader = None
        self.lock = threading.Lock()

    @property
    def process(self):
        runner = self.runner
        return runner.process if runner else None

    def _begin_pool_call(self):
        self.abort = threading.Event()
        return self.abort

    def _end_pool_call(self, abort_event):
        self.abort = None

    def _abort_current_call(self, abort_event):
        abort_event.set()
        return self.runner is not None and self.close()

    def request_disable(self):
        self.disabled = True
        runner = self.runner
        if runner is not None:
            runner.close(signal_only=True)

    def _reap_pending(self, *, timeout_s):
        return self.close(deadline=time.monotonic() + timeout_s)

    def close(self, *, deadline=None):
        until = time.monotonic() + 2.2 if deadline is None else deadline
        if not self.lock.acquire(timeout=max(0., until - time.monotonic())):
            return False
        try:
            if self.runner is None:
                return not self.launching
            if not self.runner.close(deadline=until):
                self.disabled = True
                return False
            self.runner = None
            self.reader.join(min(engine_pool.ENGINE_NATIVE_OUTPUT_READER_JOIN_S,
                                 max(0., until - time.monotonic())))
            return True
        finally:
            self.lock.release()

    def _accept(self, runner, phase, timeout):
        with self.lock:
            aborted = self.abort is not None and self.abort.is_set()
            current = self.runner is runner
            if current and not self.disabled and not aborted:
                return
        if current:
            self.close()
        if aborted:
            raise EngineWorkerTimeout(self.name, timeout, phase="job")
        if phase != "call":
            raise RuntimeError(f"{self.name} worker is disabled")
        raise self._death(phase, runner.process.returncode)

    def _death(self, phase, returncode):
        detail = f"{self.name} worker exited without a result" if phase == "call" else "EOFError: "
        return EngineWorkerDied(phase, detail, returncode=returncode)

    def _failure(self, exc, phase, timeout):
        if (self.abort and self.abort.is_set()) or (phase == "call" and isinstance(exc, RunnerTimeout)):
            raise EngineWorkerTimeout(self.name, timeout, phase="job") from exc
        if isinstance(exc, RunnerTimeout):
            raise EngineWorkerTimeout(self.name, self.startup_timeout_s, phase="initialization") from exc
        if isinstance(exc, RunnerDied):
            death = self._death(phase, exc.returncode)
            if self.disabled:
                raise death from None
            raise death from exc.__cause__
        if isinstance(exc, MissingProgram):
            raise EngineWorkerRemoteError(
                "ModuleNotFoundError", f"{exc}. Run python -m openvapour install vaporock", ""
            ) from exc
        native = exc.__cause__ if isinstance(exc.__cause__, NativeError) else exc
        if isinstance(native, NativeError):
            raise EngineWorkerRemoteError(
                "VapoRockCallError", f"{native.native_type}: {native.message}",
                native.traceback, native.disposition,
            ) from exc
        raise EngineWorkerRemoteError("VapoRockCallError", f"{type(exc).__name__}: {exc}", "") from exc

    def start(self, *, deadline=None, phase="start", job_timeout_s=None):
        timeout = self.call_timeout_s if job_timeout_s is None else job_timeout_s
        if self.disabled:
            raise RuntimeError(f"{self.name} worker is disabled")
        reader, writer = Pipe(duplex=False)
        self.launching = True
        self.reader = threading.Thread(target=engine_pool._read_native_output,
                                       args=(reader,), daemon=True)

        def launched(runner):
            writer.close()
            self.runner = runner
            if self.disabled or (self.abort and self.abort.is_set()):
                runner.close(signal_only=True)
                raise RunnerTimeout("startup cancelled")

        try:
            if self.disabled or (self.abort and self.abort.is_set()):
                raise RunnerTimeout("startup cancelled")
            self.reader.start()
            runner = vaporock.start(reuse_system=self.reuse_system,
                                    startup_timeout_s=self.startup_timeout_s,
                                    call_timeout_s=self.call_timeout_s, deadline=deadline,
                                    on_launch=launched, stderr_fd=writer.fileno(),
                                    diagnostic_log_path=self.diagnostic_log_path,
                                    watchdog_grace_s=engine_pool.ENGINE_WORKER_WATCHDOG_GRACE_S)
        except RunnerError as exc:
            self.close()
            self._failure(exc, phase, timeout)
        finally:
            self.launching = False
            writer.close()
            if self.reader.ident is None:
                reader.close()
        self._accept(runner, phase, timeout)
        return runner

    def call(self, request, *, timeout_s=None, deadline=None):
        timeout = self.call_timeout_s if timeout_s is None else max(0.001, float(timeout_s))
        if (self.abort and self.abort.is_set()) or (deadline is not None and deadline <= time.monotonic()):
            self.close()
            raise EngineWorkerTimeout(self.name, timeout, phase="job")
        if self.disabled:
            raise RuntimeError(f"{self.name} worker is disabled")
        runner = self.runner
        if runner is None or not runner.is_alive():
            startup = time.monotonic() + self.startup_timeout_s
            if deadline is not None:
                startup = min(deadline, startup)
            if runner is not None and not self.close(deadline=startup):
                raise EngineWorkerTimeout(self.name, self.startup_timeout_s, phase="initialization")
            runner = self.start(deadline=startup, phase="restart", job_timeout_s=timeout)
        until = time.monotonic() + timeout
        try:
            reply = runner.call(request, deadline=until if deadline is None else min(deadline, until))
        except (NativeError, RunnerError) as exc:
            payload = None
            if isinstance(exc, NativeError) and exc.native_type == "EmptySpeciation" and exc.evidence:
                reply = exc.evidence[-1]
                if (isinstance(reply, dict) and reply.get("empty_speciation_cause")
                        and isinstance(reply.get("rows"), list)):
                    try:
                        payload = self.project(reply, composition_wt_pct=request["composition_wt_pct"])
                        if payload.get("empty_speciation_cause") != reply["empty_speciation_cause"]:
                            payload = None
                    except (KeyError, TypeError, ValueError):
                        pass
                    except Exception:
                        self.close()
                        raise
            if payload is None:
                if isinstance(exc, NativeError):
                    self._accept(runner, "call", timeout)
                self.close()
                self._failure(exc, "call", timeout)
        else:
            payload = self.project(reply, composition_wt_pct=request["composition_wt_pct"])
        self._accept(runner, "call", timeout)
        return payload
