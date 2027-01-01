"""Translate VapoRock refusals into pool results."""

from openvapour.engines import vaporock
from openvapour.runner.failures import NativeError
from simulator.engine_pool import EngineWorkerRemoteError
from simulator.melt_backend.runner_worker import RunnerWorker


def _remote_error(exc):
    native = exc.__cause__ if isinstance(exc.__cause__, NativeError) else exc
    if isinstance(native, NativeError):
        return EngineWorkerRemoteError(
            "VapoRockCallError", f"{native.native_type}: {native.message}",
            native.traceback, native.disposition,
        )
    return EngineWorkerRemoteError("VapoRockCallError", f"{type(exc).__name__}: {exc}", "")


def vaporock_worker(*, name, reuse_system, startup_timeout_s, call_timeout_s,
                    diagnostic_log_path, project):
    def project_reply(request, reply):
        if not isinstance(reply, NativeError):
            return project(reply, composition_wt_pct=request["composition_wt_pct"])
        if reply.native_type == "EmptySpeciation" and reply.evidence:
            data = reply.evidence[-1]
            if (isinstance(data, dict) and data.get("empty_speciation_cause")
                    and isinstance(data.get("rows"), list)):
                try:
                    payload = project(data, composition_wt_pct=request["composition_wt_pct"])
                    if payload.get("empty_speciation_cause") == data["empty_speciation_cause"]:
                        return payload
                except (KeyError, TypeError, ValueError):
                    pass
        return None

    return RunnerWorker(
        name=name, engine="vaporock", project=project_reply, remote_error=_remote_error,
        start=lambda **options: vaporock.start(reuse_system=reuse_system, **options),
        startup_timeout_s=startup_timeout_s, call_timeout_s=call_timeout_s,
        diagnostic_log_path=diagnostic_log_path,
    )
