"""Check the pool boundary with the runner's stand-alone pipe fixtures."""
from concurrent.futures import ThreadPoolExecutor
import os
import sys
import time

import pytest

from openvapour.engines import vaporock
from openvapour.runner import process as transport
from openvapour.runner.failures import MissingProgram, ProtocolError, StartupError
from openvapour.runner.process import Runner
from simulator.engine_pool import EngineWorkerDied, EngineWorkerRemoteError, EngineWorkerTimeout
from simulator.melt_backend.vaporock_worker import vaporock_worker
from tests.test_openvapour_runner import DEMO, HANG, IDENTITY, MARK, READ, READY


@pytest.fixture
def worker(monkeypatch):
    def launch(*sources):
        scripts = iter(sources)

        def start(**options):
            source, *args = next(scripts)
            options.pop("registry", None)
            options.pop("reuse_system", False)
            if not options.pop("diagnostic_log_path", None):
                options.pop("watchdog_grace_s", None)
            return Runner([sys.executable, "-E", "-S", "-c", source, *args], **IDENTITY, **options)

        monkeypatch.setattr(vaporock, "start", start)

    slot = vaporock_worker(name="slot", startup_timeout_s=10., call_timeout_s=10.,
                          diagnostic_log_path=None, reuse_system=False,
                          project=lambda reply, **kwargs: reply)
    yield slot, launch
    slot.close()


@pytest.mark.parametrize("failure, name, message", [
    (MissingProgram, "ModuleNotFoundError", "python -m openvapour install vaporock"),
    (StartupError, "VapoRockCallError", "StartupError: bad install"),
    (ProtocolError, "VapoRockCallError", "ProtocolError: bad install"),
])
def test_startup_failure(worker, monkeypatch, failure, name, message):
    slot, _ = worker

    def fail(**kwargs):
        raise failure("bad install")

    monkeypatch.setattr(vaporock, "start", fail)
    with pytest.raises(EngineWorkerRemoteError) as caught:
        slot.start()
    assert caught.value.exc_name == name and message in caught.value.detail


def test_expired_deadline(worker):
    slot, launch = worker
    launch((DEMO,))
    with pytest.raises(EngineWorkerTimeout) as startup:
        slot.start(deadline=time.monotonic() - 1)
    assert startup.value.phase == "initialization"
    with pytest.raises(EngineWorkerTimeout) as caught:
        slot.call({}, deadline=time.monotonic() - 1)
    assert caught.value.phase == "job" and slot.process is None


@pytest.mark.parametrize("source, error", [
    (READY + READ + HANG, EngineWorkerTimeout),
    (READY + READ + "os._exit(17)", EngineWorkerDied),
    (READY + READ + "print('bad frame', flush=True)", EngineWorkerRemoteError),
    (DEMO, EngineWorkerRemoteError),
])
def test_failure_reaped_before_replacement(worker, source, error):
    slot, launch = worker
    launch((source,), (DEMO,))
    slot.start()
    process = slot.process
    timeout = 0.1 if error is EngineWorkerTimeout else 10.
    with pytest.raises(error) as caught:
        slot.call({"fail": True}, timeout_s=timeout)
    if error is EngineWorkerTimeout:
        assert str(caught.value) == "slot job exceeded hard timeout of 0.1s"
    elif error is EngineWorkerDied:
        assert caught.value.phase == "call" and caught.value.returncode == 17
        assert isinstance(caught.value.__cause__, EOFError)
    elif source == DEMO:
        assert caught.value.detail == "ValueError: bad melt"
        assert caught.value.failure_disposition == "refused"
        assert "ValueError: bad melt" in caught.value.remote_traceback
    else:
        assert caught.value.detail.startswith("ProtocolError:")
    assert slot.process is None and process.returncode is not None
    with pytest.raises(ChildProcessError):
        os.waitpid(process.pid, os.WNOHANG)
    assert slot.call({"composition_wt_pct": {}}) == {"composition_wt_pct": {}}


def test_close_during_solve(worker, tmp_path):
    slot, launch = worker
    entered = tmp_path / "entered"
    launch((READY + READ + MARK + HANG, entered))
    slot.start()
    process = slot.process
    with ThreadPoolExecutor(1) as executor:
        pending = executor.submit(slot.call, {})
        until = time.monotonic() + 5
        while not entered.exists():
            assert time.monotonic() < until
            time.sleep(0.01)
        assert slot.close()
        with pytest.raises(EngineWorkerDied):
            pending.result(timeout=5)
    assert process.returncode is not None and slot.process is None


@pytest.mark.parametrize("frame", ["ready", "reply", "empty"])
def test_abort_after_complete_frame(worker, monkeypatch, frame):
    slot, launch = worker
    source = DEMO
    if frame == "empty":
        source = DEMO.replace("return request", """
        from openvapour.engines.vaporock import EmptySpeciation
        error = EmptySpeciation("empty")
        error.evidence = [{"empty_speciation_cause": "payload_absent", "rows": []}]
        raise error""")
    launch((source,))
    if frame != "ready":
        slot.start()
    abort = slot._begin_pool_call()
    decode = transport.decode_line

    def cancel(*args):
        message = decode(*args)
        if frame == "empty":
            assert message["failure"]["type"] == "EmptySpeciation"
        assert slot._abort_current_call(abort)
        return message

    monkeypatch.setattr(transport, "decode_line", cancel)
    with pytest.raises(EngineWorkerTimeout) as caught:
        if frame == "ready":
            slot.start()
        else:
            slot.call({"composition_wt_pct": {}})
    assert caught.value.phase == "job" and slot.runner is None


def test_disable_after_native_failure_is_a_death(worker, monkeypatch):
    slot, launch = worker
    launch((DEMO.replace("return request", "raise ValueError('native')"),))
    slot.start()
    decode = transport.decode_line

    def disable(*args):
        message = decode(*args)
        assert message["failure"]["type"] == "ValueError"
        slot.disabled = True
        return message

    monkeypatch.setattr(transport, "decode_line", disable)
    with pytest.raises(EngineWorkerDied):
        slot.call({"composition_wt_pct": {}})
    assert slot.runner is None


def test_call_finishes_expired_shutdown(worker, monkeypatch):
    slot, launch = worker
    launch((DEMO,))
    runner = slot.start()
    decode = transport.decode_line

    def disable(*args):
        with runner._state:
            slot.request_disable()
            assert not slot._reap_pending(timeout_s=0)
            assert runner.process.poll() is None
        return decode(*args)

    monkeypatch.setattr(transport, "decode_line", disable)
    with pytest.raises(EngineWorkerDied):
        slot.call({"composition_wt_pct": {}})
    assert runner.process.returncode is not None and slot.runner is None


@pytest.mark.parametrize("abort_restart", [False, True])
def test_disable_before_ready(worker, tmp_path, abort_restart):
    slot, launch = worker
    entered = tmp_path / "entered"
    launch(("import sys, time\n" + MARK + HANG, entered))
    with ThreadPoolExecutor(1) as executor:
        if abort_restart:
            abort = slot._begin_pool_call()
            pending = executor.submit(slot.call, {}, timeout_s=3.)
        else:
            pending = executor.submit(slot.start)
        until = time.monotonic() + 5
        while not entered.exists() or slot.process is None:
            assert time.monotonic() < until
            time.sleep(0.01)
        process = slot.process
        if abort_restart:
            assert slot._abort_current_call(abort)
            with pytest.raises(EngineWorkerTimeout) as caught:
                pending.result(timeout=2)
            assert caught.value.phase == "job" and caught.value.timeout_s == 3.
        else:
            slot.request_disable()
            assert slot._reap_pending(timeout_s=1)
            with pytest.raises(EngineWorkerDied):
                pending.result(timeout=2)
    assert process.returncode is not None and slot.runner is None


def test_reap_deadline_keeps_handle(worker):
    slot, launch = worker
    launch((READY + HANG,))
    runner = slot.start()
    with slot.lock:
        assert not slot._reap_pending(timeout_s=0)
    with runner._state:
        slot.request_disable()
        assert not slot._reap_pending(timeout_s=0)
        assert slot.runner is runner
    assert slot._reap_pending(timeout_s=1)
    assert runner.process.returncode is not None and slot.runner is None


def test_replace_idle_death(worker):
    slot, launch = worker
    launch((READY,), (DEMO,))
    process = slot.start().process
    process.wait(timeout=5)
    assert slot.call({"composition_wt_pct": {}}) == {"composition_wt_pct": {}}
    assert slot.process is not process


def test_empty_without_evidence_retires_child(worker):
    slot, launch = worker
    launch(("""
from openvapour.engines.vaporock import EmptySpeciation
from openvapour.runner.process import serve, ready
def solve(request):
    raise EmptySpeciation("empty")
serve(lambda: (ready("demo", "abc"), solve))
""",))
    slot.start()
    with pytest.raises(EngineWorkerRemoteError, match="EmptySpeciation: empty"):
        slot.call({"fail": True})
    assert slot.runner is None


def test_native_output_survives_success(worker, capfd):
    slot, launch = worker
    launch((DEMO,))
    slot.call({"composition_wt_pct": {}})
    assert slot.close()
    output = capfd.readouterr().err
    assert output.index("native import") < output.index("native call")


def test_timeout_writes_stack_before_reaping(worker, tmp_path):
    slot, launch = worker
    slot.diagnostic_log_path = tmp_path / "diagnostics"
    launch(("""
import sys, signal, faulthandler
log = open(sys.argv[1], 'a')
faulthandler.register(signal.SIGUSR1, file=log)
def hung_native_call():
    time.sleep(60)
""" + READY + READ + "hung_native_call()", slot.diagnostic_log_path))
    slot.start()
    with pytest.raises(EngineWorkerTimeout):
        slot.call({}, timeout_s=0.2)
    assert "hung_native_call" in slot.diagnostic_log_path.read_text()
    assert slot.process is None
