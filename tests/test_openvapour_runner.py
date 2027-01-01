"""Exercise the runner over real pipes with no engine installed."""

from concurrent.futures import ThreadPoolExecutor
import errno
import fcntl
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from openvapour.runner import process
from openvapour.runner.failures import (
    MissingProgram, NativeError, ProtocolError, RunnerDied, RunnerTimeout, StartupError,
)
from openvapour.runner.process import Runner

IDENTITY = dict(engine_version="demo", datafile_fingerprint="abc")
DEMO = """
import os
from openvapour.runner.process import serve, ready

def bootstrap():
    print("engine import", flush=True)
    os.write(1, b"native import\\n")
    assert os.path.sameopenfile(0, os.open(os.devnull, os.O_RDONLY))
    def solve(request):
        print("engine call", flush=True)
        os.write(1, b"native call\\n")
        if "noise" in request:
            os.write(2, b"x" * 2_000_000 + b"last diagnostic")
        if "fail" in request:
            error = ValueError("bad melt")
            error.failure_disposition = "refused"
            error.code = "invalid"
            error.details = {"row": 4}
            error.evidence = [["b", 2], ["a", 1], ["b", 0]]
            raise error
        return request
    return ready("demo", "abc"), solve

serve(bootstrap)
"""
READY = """
import os, sys, signal, time
print('{"protocol_version":2,"engine_version":"demo","datafile_fingerprint":"abc"}', flush=True)
"""
READ = "sys.stdin.buffer.readline()\n"
HANG = "time.sleep(60)\n"


@pytest.fixture
def launch():
    runners = []

    def start(source=DEMO, *args, **options):
        runner = Runner([sys.executable, "-E", "-S", "-c", source, *args],
                        **(IDENTITY | options))
        runners.append(runner)
        return runner

    yield start
    for runner in runners:
        runner.close()


def test_warm_large_messages(launch):
    first = launch()
    values = [-0.0, math.ulp(0.0), sys.float_info.max]
    tags = [{"nonfinite": token} for token in ("nan", "inf", "-inf")]
    payload = {"table": "x" * 1_000_000, "noise": 1, "values": values, "tags": tags}
    result = first.call(payload)
    assert result == payload
    assert [v.hex() for v in result["values"]] == [v.hex() for v in values]
    assert first.call({"k": 3}) == {"k": 3}
    first.close()
    assert len(first._stderr) <= 65536
    assert b"last diagnostic" in first._stderr


def test_package_alone(tmp_path):
    shutil.copytree(Path(__file__).parents[1] / "openvapour", tmp_path / "openvapour")
    script = f"""
import importlib.util, sys
assert importlib.util.find_spec("simulator") is None
from openvapour.runner.process import Runner
runner = Runner([sys.executable, "-E", "-S", "-c", {DEMO!r}], **{IDENTITY!r})
try:
    assert runner.call({{"k": 1}}) == {{"k": 1}}
    from openvapour.runner.failures import NativeError
    try:
        runner.call({{"fail": 1}})
    except NativeError as exc:
        assert exc.native_type == "ValueError"
    else:
        raise AssertionError("missing native failure")
finally:
    runner.close()
"""
    subprocess.run([sys.executable, "-E", "-S", "-c", script], cwd=tmp_path,
                   check=True, timeout=30)


@pytest.mark.parametrize("source", [
    READY.replace(":2", ":1"), READY.replace("demo", "other"), READY.replace("abc", "xyz"),
])
def test_reject_wrong_ready(launch, source):
    with pytest.raises(ProtocolError):
        launch(source)


@pytest.mark.parametrize("line", [
    b'{"id":1,"reply":{"a":[NaN]}}\n',
    b'{"id":1,"reply":{"a":[Infinity]}}\n', b'{"id":1,"reply":{"a":[1e400]}}\n',
    b'{"id":1,"reply":{"a":0,"a":1}}\n',
    b'{"id":2,"reply":{}}\n', b'{"id":1,"request":{}}\n', b"junk\n", b"x" * 8192,
])
def test_discard_bad_reply(launch, line):
    runner = launch(READY + READ + f"os.write(1, {line!r})\n" + HANG, max_line_bytes=8192)
    with pytest.raises(ProtocolError):
        runner.call({})
    assert runner._process.returncode is not None
    with pytest.raises(RunnerDied):
        runner.call({})


def expire_when_blocked(monkeypatch, marker):
    # Advance only once the peer confirmed its state AND the pipe is blocked.
    class Selector(process.selectors.DefaultSelector):
        def select(self, timeout=None):
            events = super().select(timeout)
            if not events and marker.exists():
                monkeypatch.setattr(process, "time", SimpleNamespace(
                    monotonic=lambda: time.monotonic() + 120,
                ))
            return events

    monkeypatch.setattr(process.selectors, "DefaultSelector", Selector)


MARK = "open(sys.argv[1], 'w').close()\n"


def test_startup_hang(launch, monkeypatch, tmp_path):
    marker = tmp_path / "starting"
    expire_when_blocked(monkeypatch, marker)
    with pytest.raises(RunnerTimeout) as caught:
        launch("import sys, time\n" + MARK + HANG, marker, startup_timeout_s=15)
    assert marker.exists()
    assert caught.value.stage == "startup" and caught.value.cleanup_ok


@pytest.mark.parametrize("before_hang", ["", READ, READ + "os.write(1, b'{}')\n"])
def test_deadline_through_last_byte(launch, before_hang, monkeypatch, tmp_path):
    marker = tmp_path / "blocked"
    runner = launch(READY + "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                    + before_hang + MARK + HANG, marker, call_timeout_s=15)
    expire_when_blocked(monkeypatch, marker)
    with pytest.raises(RunnerTimeout) as caught:
        runner.call({"data": "a" * 2_000_000})
    assert marker.exists()
    assert caught.value.stage == "call" and caught.value.cleanup_ok
    assert caught.value.signal == signal.SIGKILL


def test_caller_budget(launch):
    with pytest.raises(RunnerTimeout):
        launch(deadline=time.monotonic() - 1)
    runner = launch(READY + HANG)
    with pytest.raises(RunnerTimeout):
        runner.call({}, deadline=time.monotonic() - 1)
    # An idle healthy engine leaves on closed stdin. That is not a death.
    runner = launch()
    with pytest.raises(RunnerTimeout) as caught:
        runner.call({}, deadline=time.monotonic() - 1)
    assert caught.value.returncode == -signal.SIGKILL
    assert caught.value.cleanup_ok


def test_close_during_call(launch, tmp_path):
    entered = tmp_path / "entered"
    runner = launch(READY + READ + MARK + HANG, entered)
    errors = []

    def call():
        try:
            runner.call({})
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=call)
    thread.start()
    try:
        until = time.monotonic() + 10
        while not entered.exists():
            assert time.monotonic() < until
            time.sleep(0.02)
        with pytest.raises(RuntimeError, match="busy"):
            runner.call({})
    finally:
        runner.close()
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], RunnerDied)
    assert runner._process.returncode is not None


def test_stop_missed_by_a_taken_lock_ends_the_call(launch, tmp_path):
    entered = tmp_path / "entered"
    runner = launch(READY + READ + MARK + HANG, entered, call_timeout_s=30)
    errors = []

    def call():
        try:
            runner.call({})
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=call)
    thread.start()
    until = time.monotonic() + 10
    while not entered.exists():
        assert time.monotonic() < until
        time.sleep(0.02)
    with runner._state:
        assert not runner.close(signal_only=True)
        assert runner.process.poll() is None
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], RunnerDied)
    assert runner.process.returncode is not None


def test_owner_group_kill_stops_hung_child(tmp_path):
    path = tmp_path / "lock"
    marker = tmp_path / "entered"
    source = READY + READ + """
import fcntl
lock = open(sys.argv[1], "w")
fcntl.flock(lock, fcntl.LOCK_EX)
open(sys.argv[2], "w").write(str(os.getpid()))
""" + HANG
    owner = f"""
import sys
from openvapour.runner.process import Runner
Runner([sys.executable, "-c", {source!r}, *sys.argv[1:]], **{IDENTITY!r}).call({{}})
"""
    with subprocess.Popen([sys.executable, "-E", "-S", "-c", owner, path, marker],
                          start_new_session=True) as process_owner:
        try:
            until = time.monotonic() + 10
            while not marker.exists() or not marker.stat().st_size:
                assert time.monotonic() < until
                time.sleep(0.01)
            assert os.getpgid(int(marker.read_text())) == process_owner.pid
        finally:
            os.killpg(process_owner.pid, signal.SIGKILL)
    with path.open() as lock:
        until = time.monotonic() + 10
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                assert time.monotonic() < until
                time.sleep(0.02)


def test_death_before_ready(launch):
    with pytest.raises(RunnerDied) as caught:
        launch("import os; os._exit(7)")
    assert caught.value.stage == "startup"
    assert caught.value.returncode == 7
    assert caught.value.cleanup_ok


def test_death_between_calls(launch):
    runner = launch(READY + READ + """print('{"id":1,"reply":{}}', flush=True)""")
    assert runner.call({}) == {}
    runner._process.wait(timeout=10)
    with pytest.raises(RunnerDied):
        runner.call({})


def test_death_mid_reply(launch):
    runner = launch(READY + READ + "os.write(1, b'{'); os._exit(7)")
    with pytest.raises(RunnerDied):
        runner.call({})


def test_missing_program(tmp_path):
    with pytest.raises(MissingProgram) as caught:
        Runner([tmp_path / "absent"], **IDENTITY)
    assert caught.value.stage == "startup"
    assert caught.value.signal is None and caught.value.cleanup_ok


def test_startup_exception(launch):
    with pytest.raises(StartupError) as caught:
        launch("""
from openvapour.runner.process import serve
def bootstrap():
    raise ImportError("engine absent")
serve(bootstrap)
""")
    assert caught.value.cleanup_ok
    cause = caught.value.__cause__
    assert isinstance(cause, NativeError)
    assert cause.native_type == "ImportError"
    assert "ImportError: engine absent" in cause.traceback


def test_native_error_leaves_reuse_to_caller(launch):
    runner = launch()
    with pytest.raises(NativeError) as caught:
        runner.call({"fail": 1})
    exc = caught.value
    assert (exc.native_type, exc.message) == ("ValueError", "bad melt")
    assert (exc.disposition, exc.code) == ("refused", "invalid")
    assert exc.details == {"row": 4}
    assert exc.evidence == [["b", 2], ["a", 1], ["b", 0]]
    assert "in solve" in exc.traceback and "ValueError: bad melt" in exc.traceback
    assert runner.call({"next": 1}) == {"next": 1}


def test_bad_failure_is_terminal(launch):
    runner = launch(READY + READ + """print('{"id":1,"failure":{}}', flush=True)""")
    with pytest.raises(ProtocolError) as caught:
        runner.call({})
    assert caught.value.cleanup_ok and caught.value.stage == "call"


def test_signal_and_late_stderr(launch):
    runner = launch(READY + READ + """
os.write(2, b"start" + b"!" * 2_000_000 + b"last diagnostic")
os.kill(os.getpid(), signal.SIGKILL)
""")
    with pytest.raises(RunnerDied) as caught:
        runner.call({})
    exc = caught.value
    assert exc.stage == "call" and exc.cleanup_ok
    assert exc.signal == signal.SIGKILL
    assert len(exc.stderr) <= 65536
    assert exc.stderr.endswith("last diagnostic")


def test_simultaneous_calls(launch, tmp_path):
    # Neither peer replies until both requests have crossed their pipes.
    source = READY + READ + MARK + """
while not os.path.exists(sys.argv[2]):
    time.sleep(0.01)
print('{"id":1,"reply":{}}', flush=True)
"""
    a, b = tmp_path / "a", tmp_path / "b"
    runners = [launch(source, a, b), launch(source, b, a)]
    with ThreadPoolExecutor(2) as executor:
        calls = [executor.submit(r.call, {}) for r in runners]
        try:
            assert [call.result(timeout=15) for call in calls] == [{}, {}]
        finally:
            for runner in runners:
                runner.close()


def test_exec_inherits_neither_channel(launch):
    check = """
import os, sys
assert os.path.sameopenfile(0, os.open(os.devnull, os.O_RDONLY))
for fd in os.listdir('/dev/fd'):
    try:
        info = os.fstat(int(fd))
    except OSError:
        continue
    assert str(info.st_ino) not in sys.argv[1:]
"""
    source = f"""
import os, subprocess, sys
from openvapour.runner.process import serve, ready
pipes = [str(os.fstat(fd).st_ino) for fd in (0, 1)]
def handler(request):
    subprocess.run([sys.executable, "-c", {check!r}, *pipes], close_fds=False, check=True)
    return request
serve(lambda: (ready("demo", "abc"), handler))
"""
    assert launch(source).call({"full": False}) == {"full": False}


def test_signal_before_interrupted_reap_and_never_again(launch, monkeypatch):
    runner = launch(READY + HANG)
    seen = []
    kill = os.kill

    def record(pid, sig):
        seen.append((pid, runner._process.returncode))
        kill(pid, sig)

    def interrupted_wait(timeout):
        # Simulate waitpid returning just before Popen caches returncode.
        os.waitpid(runner._process.pid, 0)
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "kill", record)
    with monkeypatch.context() as patch:
        patch.setattr(runner._process, "wait", interrupted_wait)
        with pytest.raises(KeyboardInterrupt):
            runner.close()
    assert runner.close()
    assert seen == [(runner._process.pid, None)]


def test_close_after_external_wait_does_not_signal_cached_pid(launch, monkeypatch):
    runner = launch(READY)
    runner._process.wait(timeout=10)
    monkeypatch.setattr(os, "kill", lambda *_: pytest.fail("stale pid"))
    assert runner.close()


def test_interrupted_close_resumes(launch, monkeypatch):
    runner = launch(READY + HANG)

    def interrupt(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(os, "kill", interrupt)
        with pytest.raises(KeyboardInterrupt):
            runner.close()
    assert runner.close()
    assert runner._process.returncode is not None


def test_close_reaps_before_propagating_interrupt(launch, monkeypatch):
    runner = launch(READY + HANG)
    kill = runner.process.kill

    def interrupt_once():
        monkeypatch.setattr(runner.process, "kill", kill)
        raise KeyboardInterrupt

    monkeypatch.setattr(runner.process, "kill", interrupt_once)
    with pytest.raises(KeyboardInterrupt):
        runner.close()
    assert runner.process.returncode == -signal.SIGKILL
    assert runner not in process._live


def test_exit_hook_reaps_forgotten_runner():
    script = f"""
import sys
from openvapour.runner.process import Runner
for _ in range(4):
    runner = Runner([sys.executable, "-c", {READY + HANG!r}], **{IDENTITY!r})
    print(runner._process.pid)
"""
    pids = subprocess.check_output([sys.executable, "-E", "-S", "-c", script], timeout=15)
    assert len(pids.split()) == 4
    for pid in pids.split():
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)


def test_exit_signals_every_child_before_waiting(launch, monkeypatch):
    # Another test in this process may keep a runner of its own.
    monkeypatch.setattr(process, "_live", set())
    runners = [launch(READY + HANG) for _ in range(3)]
    signals = []
    kill = os.kill
    wait = subprocess.Popen.wait

    def record(pid, sig):
        signals.append(pid)
        kill(pid, sig)

    def reap(child, timeout):
        assert set(signals) == {runner._process.pid for runner in runners}
        return wait(child, timeout=timeout)

    monkeypatch.setattr(os, "kill", record)
    monkeypatch.setattr(subprocess.Popen, "wait", reap)
    process._close_all()
    assert all(runner._process.returncode is not None for runner in runners)


def test_cleanup_lock_uses_remaining_budget(launch):
    runner = launch()
    with ThreadPoolExecutor(1) as executor, runner._state:
        assert not executor.submit(runner._close, time.monotonic()).result(timeout=10)
    assert runner.close()


def test_minimum_runner_limit(launch):
    with pytest.raises(ValueError, match="8192"):
        launch(max_line_bytes=8191)
    with pytest.raises(ValueError, match="8192"):
        process.serve(None, max_line_bytes=8191)


@pytest.mark.parametrize("bootstrap", [False, True])
@pytest.mark.parametrize(("metadata", "reason"), [
    ("details = object()", "unexpected object"),
    ("evidence = [float('nan')]", "nonfinite"),
    ("evidence = ['x' * 9000]", "exceeds"),
])
def test_native_metadata_dropped(launch, bootstrap, metadata, reason):
    source = f"""
from openvapour.runner.process import serve, ready
def refuse(*args):
    error = ValueError("bad melt")
    error.failure_disposition = "refused"
    error.{metadata}
    raise error

serve(refuse if {bootstrap} else lambda: (ready("demo", "abc"), refuse),
      max_line_bytes=8192)
"""
    if bootstrap:
        with pytest.raises(StartupError) as caught:
            launch(source, max_line_bytes=8192)
        refusal = caught.value.__cause__
    else:
        runner = launch(source, max_line_bytes=8192)
        with pytest.raises(NativeError) as caught:
            runner.call({})
        refusal = caught.value
    assert isinstance(refusal, NativeError)
    assert refusal.native_type == "ValueError"
    assert refusal.message == "bad melt"
    assert refusal.disposition == "refused"
    assert reason in refusal.details["metadata_dropped"]


def test_unprintable_codec_error_keeps_the_refusal(launch):
    source = """
from openvapour.runner.process import serve, ready
class Broken(dict):
    def items(self):
        raise ValueError(chr(0xd800))
def refuse(request):
    error = ValueError("bad melt")
    error.details = Broken(a=1)
    raise error
serve(lambda: (ready("demo", "abc"), refuse))
"""
    with pytest.raises(NativeError) as caught:
        launch(source).call({})
    assert caught.value.message == "bad melt"
    assert "ud800" in caught.value.details["metadata_dropped"]


def test_selector_error_is_local(launch, monkeypatch):
    runner = launch(READY + HANG)

    def exhausted():
        raise OSError(errno.EMFILE, "no descriptors")

    monkeypatch.setattr(process.selectors, "DefaultSelector", exhausted)
    with pytest.raises(OSError) as caught:
        runner.call({})
    assert caught.value.errno == errno.EMFILE
    assert runner._process.returncode is not None
    assert runner.close()


def test_exit_observed_at_deadline(launch):
    runner = launch(READY)
    runner._process.wait(timeout=10)
    with pytest.raises(RunnerDied) as caught:
        runner.call({}, deadline=time.monotonic() - 1)
    assert caught.value.returncode == 0
    assert caught.value.cleanup_ok


@pytest.mark.parametrize("number", [errno.EMFILE, errno.ENFILE])
def test_launch_descriptor_error_is_local(launch, monkeypatch, number):
    def exhausted(*args, **kwargs):
        raise OSError(number, "no descriptors")

    monkeypatch.setattr(subprocess, "Popen", exhausted)
    with pytest.raises(OSError) as caught:
        launch()
    assert caught.value.errno == number


def test_minimum_frame_preserves_escaped_refusal(launch):
    source = r"""
from openvapour.runner.process import serve, ready
def refuse(request):
    error = ValueError("\ud800" + "x" * 2000)
    error.details = object()
    error.failure_disposition = "refused"
    raise error
serve(lambda: (ready("demo", "abc"), refuse), max_line_bytes=8192)
"""
    runner = launch(source, max_line_bytes=8192)
    with pytest.raises(NativeError) as caught:
        runner.call({})
    assert caught.value.native_type == "ValueError"
    assert caught.value.message == r"\ud800" + "x" * 994
    assert caught.value.disposition == "refused"
    assert "metadata_dropped" in caught.value.details
