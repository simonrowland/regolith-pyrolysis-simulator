"""Keep local System spies observable while exercising the child session and failure codec."""
import sys
from types import SimpleNamespace
from unittest.mock import patch

from openvapour.install import verify

from openvapour.engines import vaporock
from openvapour.runner.failures import NativeError, StartupError, _native_failure
from simulator.melt_backend.vaporock import VapoRockBackend, _vaporock_worker_payload


def fail_start(monkeypatch, error):
    def start(**kwargs):
        try:
            raise error
        except Exception as exc:
            raise StartupError(str(exc)) from NativeError(_native_failure(exc))
    monkeypatch.setattr(vaporock, "start", start)


def install_double(monkeypatch, module):
    if not hasattr(module, "System"):
        monkeypatch.setattr(VapoRockBackend, "_vaporock", module)
        return

    monkeypatch.setattr(VapoRockBackend, "_vaporock", None)

    modules = {"vaporock": module}
    if getattr(module, "equil", None) is not None:
        modules["vaporock.equil"] = module.equil

    def start(*, registry=None, reuse_system=False, startup_timeout_s=30., call_timeout_s=60.,
              deadline=None, on_launch=None, stderr_fd=None, diagnostic_log_path=None,
              watchdog_grace_s=0.):
        with patch.object(verify, "identity", return_value=("test", "fixture")), \
                patch.dict(sys.modules, modules), \
                patch.object(sys, "argv", ["child", str(int(reuse_system))]):
            try:
                _, session = vaporock._bootstrap()
            except vaporock.VapoRockIncompatibleAPI as exc:
                raise StartupError(str(exc)) from NativeError(_native_failure(exc))

        def call(request, *, deadline=None):
            try:
                with patch.dict(sys.modules, modules):
                    return session(request)
            except Exception as exc:
                raise NativeError(_native_failure(exc)) from exc

        runner = SimpleNamespace(call=call, close=lambda **kw: True, is_alive=lambda: True, process=None)
        if on_launch is not None:
            on_launch(runner)
        return runner

    monkeypatch.setattr(vaporock, "start", start)


def project(session, request):
    try:
        reply = session(request)
    except vaporock.EmptySpeciation as exc:
        reply = exc.evidence[-1]
    return _vaporock_worker_payload(reply, composition_wt_pct=request["composition_wt_pct"])
